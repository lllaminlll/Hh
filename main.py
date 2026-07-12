"""hh.ru автоотклик — CLI.

Команды:
  python main.py run [--dry-run] [--live]   основной запуск (первый — всегда dry-run)
  python main.py stats                      статистика из SQLite
  python main.py manual                     список вакансий для ручной обработки
  python main.py sync                       подтянуть статусы откликов из hh
  python main.py login                      сохранить сессию браузера для mode: browser
"""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from src.appliers.api import ApiApplier
from src.appliers.base import Applier, StopRunError
from src.config import AppConfig, Secrets, load_config
from src.cover_letter import CoverLetterGenerator
from src.filters import check_details, check_search_item
from src.models import (
    ApplyStatus,
    applied_count_today,
    blocked_vacancy_ids,
    create_session_factory,
    has_any_applications,
    record_application,
    record_skip,
    update_negotiation_states,
)
from src.report import RunReport, export_manual_csv, show_manual, show_stats
from src.scoring import VacancyScorer
from src.search import HHClient
from src.utils import RateLimitExhaustedError, parse_hh_datetime


def make_applier(
    cfg: AppConfig,
    secrets: Secrets,
    letters: CoverLetterGenerator,
    session: Any = None,
) -> Applier:
    if cfg.mode == "api":
        return ApiApplier(
            user_agent=cfg.user_agent,
            access_token=secrets.hh_access_token,
            resume_id=cfg.resume_id,
        )
    # импорт здесь, чтобы api-режим работал без установленного playwright
    from src.appliers.browser import BrowserApplier

    answers = letters if cfg.cover_letter.answer_questions else None
    return BrowserApplier(cfg.browser, answers=answers, session=session)


async def run_pipeline(config_path: Path, dry_run_flag: bool, live_flag: bool) -> None:
    cfg = load_config(config_path)
    secrets = Secrets()
    session_factory = create_session_factory(cfg.db_path)

    dry_run = dry_run_flag
    if not dry_run and not live_flag and not has_any_applications(session_factory):
        logger.info(
            "Первый запуск — включаю dry-run, чтобы ты посмотрел выборку вакансий. "
            "Для реальной отправки: python main.py run --live"
        )
        dry_run = True

    if not secrets.hh_access_token:
        if cfg.mode == "api":
            logger.error(
                "HH_ACCESS_TOKEN не задан в .env — отклики через API невозможны. "
                "Пока нет токена, можно работать в mode: browser (поиск анонимный, "
                "отклики через сохранённую сессию браузера)"
            )
            sys.exit(1)
        logger.warning(
            "HH_ACCESS_TOKEN не задан — работаем через браузерную сессию. Фильтр "
            "по relations (уже откликался) недоступен; дубли отсекаются по локальной "
            "базе и по отметке «вы откликались» на самой странице вакансии"
        )
    if cfg.resume_id in ("", "XXXX"):
        logger.error("resume_id не заполнен в config.yaml (возьми хэш из URL hh.ru/resume/<хэш>)")
        sys.exit(1)

    applied_today = applied_count_today(session_factory)
    if applied_today >= cfg.limits.max_per_day:
        logger.warning(
            "Дневной лимит {} уже исчерпан ({} откликов сегодня) — стоп",
            cfg.limits.max_per_day,
            applied_today,
        )
        return
    budget = min(cfg.limits.max_per_run, cfg.limits.max_per_day - applied_today)

    browser_mode = cfg.mode == "browser"
    known = blocked_vacancy_ids(session_factory)
    report = RunReport()
    letters = CoverLetterGenerator(cfg.cover_letter, secrets.anthropic_api_key or None)
    hh: HHClient | None = None
    session: Any = None
    applier: Applier | None = None

    try:
        queries = cfg.search.text if isinstance(cfg.search.text, list) else [cfg.search.text]
        logger.info("Поиск вакансий: {} (режим: {}, dry-run: {})", " | ".join(queries), cfg.mode, dry_run)

        if browser_mode:
            # поиск через сайт hh.ru в браузере (api.hh.ru закрыт для соискателей)
            from src.browser_search import BrowserSearch
            from src.browser_session import BrowserSession

            session = BrowserSession(cfg.browser)
            await session.start()
            items = await BrowserSearch(session.page).search(cfg.search)
        else:
            hh = HHClient(cfg.user_agent, secrets.hh_access_token or None)
            items = await hh.search_vacancies(cfg.search)

        report.found = len(items)
        logger.info("Найдено вакансий: {}", len(items))

        scorer = VacancyScorer(cfg.scoring) if cfg.scoring.enabled else None

        # --- фильтрация по данным поисковой выдачи + rule-based скоринг ---
        candidates: list[dict[str, Any]] = []
        for item in items:
            decision = check_search_item(item, cfg, known)
            if decision.action == "manual":
                report.add_manual(item, decision.reason)
                if not dry_run:
                    record_application(session_factory, item, ApplyStatus.MANUAL, decision.reason)
                continue
            if decision.action == "skip":
                report.skipped[decision.reason] += 1
                # скипы пересматриваются на каждом запуске; пишем через upsert,
                # чтобы не раздувать журнал; already_applied не пишем вовсе
                if not dry_run and decision.reason != "already_applied":
                    record_skip(session_factory, item, decision.reason)
                continue

            # прошёл базовые фильтры -> считаем релевантность
            if scorer is not None:
                result = scorer.score(item)
                item["_score"] = result.score
                if not result.is_relevant:
                    reason = f"low_score:{result.score}"
                    if result.red_flags:
                        reason = f"{result.red_flags[0]}"
                    report.skipped[reason] += 1
                    if not dry_run:
                        record_skip(session_factory, item, reason)
                    continue
            if scorer is not None:
                report.scores.append(int(item["_score"]))
            candidates.append(item)

        # лучшие вакансии первыми: сначала remote, потом по убыванию score
        if scorer is not None:
            candidates.sort(
                key=lambda v: (
                    0 if (v.get("schedule") or {}).get("id") == "remote" else 1,
                    -int(v.get("_score", 0)),
                )
            )

        logger.info("Кандидатов после фильтров: {} (лимит на этот запуск: {})", len(candidates), budget)

        if not dry_run:
            applier = make_applier(cfg, secrets, letters, session=session)
            await applier.start()

        # --- отклики: строго последовательно, с паузами ---
        sent = 0
        for item in candidates:
            if sent >= budget:
                logger.info("Достигнут лимит откликов на запуск — стоп")
                break

            vacancy_id = str(item["id"])
            if browser_mode:
                # деталей через API нет; работаем по данным поисковой выдачи,
                # а тесты/вопросы/внешние отклики ловит сам браузерный отклик
                details = item
            else:
                assert hh is not None
                try:
                    details = await hh.vacancy_details(vacancy_id)
                except httpx.HTTPError as exc:
                    logger.warning("Не удалось получить детали вакансии {}: {}", vacancy_id, exc)
                    report.errors += 1
                    if not dry_run:
                        record_application(session_factory, item, ApplyStatus.ERROR, f"details:{exc}")
                    continue

                decision = check_details(details)
                if decision.action == "manual":
                    report.add_manual(details, decision.reason)
                    if not dry_run:
                        record_application(session_factory, details, ApplyStatus.MANUAL, decision.reason)
                    continue
                if decision.action == "skip":
                    report.skipped[decision.reason] += 1
                    if not dry_run:
                        record_skip(session_factory, details, decision.reason)
                    continue

            score = int(item.get("_score", -1))
            if dry_run:
                logger.info(
                    "[dry-run] Откликнулись бы [score {}]: {} — {} ({})",
                    score,
                    details.get("name"),
                    (details.get("employer") or {}).get("name"),
                    details.get("alternate_url"),
                )
                report.applied += 1
                sent += 1
                continue

            message = await letters.generate(details)
            assert applier is not None
            result = await applier.apply(details, message)
            sent_message = message
            if result.note:
                sent_message = f"{message}\n\n--- Ответы на вопросы ---\n{result.note}"
            record_application(
                session_factory, details, result.status, result.reason,
                message=sent_message, score=score,
            )

            if result.status == ApplyStatus.APPLIED:
                report.applied += 1
                sent += 1
                logger.info(
                    "Отклик отправлен ({}/{}): {} — {}",
                    sent,
                    budget,
                    details.get("name"),
                    (details.get("employer") or {}).get("name"),
                )
            elif result.status == ApplyStatus.MANUAL:
                report.add_manual(details, result.reason)
            elif result.status == ApplyStatus.SKIPPED:
                report.skipped[result.reason] += 1
            else:
                report.errors += 1
                logger.warning("Ошибка отклика на {}: {}", vacancy_id, result.reason)

            pause = random.uniform(cfg.limits.pause_min_sec, cfg.limits.pause_max_sec)
            logger.debug("Пауза {:.1f} с", pause)
            await asyncio.sleep(pause)

    except StopRunError as exc:
        logger.error("Запуск остановлен: {}", exc)
    except RateLimitExhaustedError as exc:
        logger.error("Запуск остановлен по rate limit: {}", exc)
    finally:
        if applier is not None:
            await applier.close()
        if hh is not None:
            await hh.close()
        if session is not None:
            await session.close()

    report.log_summary(dry_run)
    export_manual_csv(report.manual, Path(cfg.manual_review_csv))


async def sync_negotiations(config_path: Path) -> None:
    """Подтягивает статусы переговоров (приглашение/отказ) из GET /negotiations."""
    cfg = load_config(config_path)
    secrets = Secrets()
    if not secrets.hh_access_token:
        logger.error("HH_ACCESS_TOKEN не задан в .env — синк статусов невозможен")
        sys.exit(1)

    session_factory = create_session_factory(cfg.db_path)
    hh = HHClient(cfg.user_agent, secrets.hh_access_token)
    try:
        negotiations = await hh.list_negotiations()
    finally:
        await hh.close()

    states: dict[str, tuple[str, Any]] = {}
    for negotiation in negotiations:
        vacancy = negotiation.get("vacancy") or {}
        vacancy_id = str(vacancy.get("id") or "")
        state = ((negotiation.get("state") or {}).get("id")) or ""
        if vacancy_id and state:
            states[vacancy_id] = (state, parse_hh_datetime(negotiation.get("updated_at")))

    changed = update_negotiation_states(session_factory, states)
    logger.info(
        "Переговоров получено: {}, статусов обновлено: {}. Смотри: python main.py stats",
        len(negotiations),
        changed,
    )


def _require_tg_secrets(secrets: Secrets) -> None:
    if not secrets.tg_api_id or not secrets.tg_api_hash:
        logger.error(
            "TG_API_ID / TG_API_HASH не заданы в .env. Получи их на my.telegram.org "
            "(API development tools) и добавь в .env"
        )
        sys.exit(1)


async def telegram_login(config_path: Path) -> None:
    """Интерактивный вход в Telegram: спросит телефон и код, сохранит сессию."""
    cfg = load_config(config_path)
    secrets = Secrets()
    _require_tg_secrets(secrets)
    from telethon import TelegramClient

    client = TelegramClient(cfg.telegram.session_file, secrets.tg_api_id, secrets.tg_api_hash)
    await client.start()  # интерактивно: телефон -> код из Telegram
    me = await client.get_me()
    logger.info("Вошли как {} (@{}). Сессия сохранена в {}.session",
                me.first_name, me.username or "—", cfg.telegram.session_file)
    await client.disconnect()


async def telegram_listen(config_path: Path) -> None:
    """Слушает чаты AI-рекрутеров и отвечает (или готовит черновики)."""
    cfg = load_config(config_path)
    secrets = Secrets()
    _require_tg_secrets(secrets)
    if not secrets.anthropic_api_key:
        logger.error("ANTHROPIC_API_KEY не задан в .env — без него ответы генерировать нечем")
        sys.exit(1)
    if not Path(f"{cfg.telegram.session_file}.session").exists():
        logger.error("Сессия Telegram не найдена — сначала выполни: python main.py tg-login")
        sys.exit(1)

    from src.telegram_recruiter import RecruiterAutoReply

    bot = RecruiterAutoReply(
        cfg.telegram,
        cfg.cover_letter,
        secrets.tg_api_id,
        secrets.tg_api_hash,
        secrets.anthropic_api_key,
    )
    try:
        await bot.run()
    finally:
        await bot.close()


async def login_flow(config_path: Path) -> None:
    """Открывает браузер для ручного логина и сохраняет storage_state."""
    cfg = load_config(config_path)
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        await page.goto("https://hh.ru/account/login")
        logger.info("Войди в аккаунт hh.ru в открывшемся окне, затем вернись сюда и нажми Enter")
        await asyncio.to_thread(input)
        await context.storage_state(path=cfg.browser.storage_state)
        await browser.close()
    logger.info("Сессия сохранена в {}", cfg.browser.storage_state)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Автоотклик на вакансии hh.ru")
    parser.add_argument("--config", default="config.yaml", help="путь к config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="основной запуск")
    run_cmd.add_argument("--dry-run", action="store_true", help="без реальной отправки откликов")
    run_cmd.add_argument("--live", action="store_true", help="принудительно реальная отправка (в т.ч. при первом запуске)")

    sub.add_parser("stats", help="статистика за сегодня/всего")
    sub.add_parser("manual", help="список вакансий для ручной обработки")
    sub.add_parser("sync", help="подтянуть статусы откликов (приглашение/отказ) из hh")
    sub.add_parser("login", help="сохранить сессию браузера для mode: browser")
    sub.add_parser("tg-login", help="вход в Telegram для автоответов рекрутерам")
    sub.add_parser("telegram", help="слушать чаты AI-рекрутеров (ГигаРекрутер) и отвечать")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    config_path = Path(args.config)

    if args.command == "run":
        asyncio.run(run_pipeline(config_path, args.dry_run, args.live))
    elif args.command == "stats":
        cfg = load_config(config_path)
        show_stats(create_session_factory(cfg.db_path))
    elif args.command == "manual":
        cfg = load_config(config_path)
        show_manual(create_session_factory(cfg.db_path))
    elif args.command == "sync":
        asyncio.run(sync_negotiations(config_path))
    elif args.command == "login":
        asyncio.run(login_flow(config_path))
    elif args.command == "tg-login":
        asyncio.run(telegram_login(config_path))
    elif args.command == "telegram":
        asyncio.run(telegram_listen(config_path))


if __name__ == "__main__":
    main()
