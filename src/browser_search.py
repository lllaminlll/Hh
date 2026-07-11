"""Поиск вакансий через сайт hh.ru в браузере (в обход закрытого api.hh.ru).

Парсит страницы поисковой выдачи hh.ru/search/vacancy под сохранённой
сессией пользователя и приводит карточки к тому же формату dict, что и API,
чтобы дальше работали фильтры, скоринг и отклики без изменений.

Селекторы hh (data-qa) вынесены в константы — при обновлении вёрстки
править здесь.
"""
from __future__ import annotations

import asyncio
import random
import re
from typing import Any
from urllib.parse import urlencode

from loguru import logger
from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from src.config import SearchConfig

SEARCH_URL = "https://hh.ru/search/vacancy"
MAX_PAGES = 20  # предохранитель: не листать бесконечно
PAGE_PAUSE_RANGE = (1.5, 3.5)

# --- Селекторы карточки вакансии (могут меняться при обновлении вёрстки) ---
CARD = '[data-qa="vacancy-serp__vacancy"], [data-qa="vacancy-serp__vacancy_premium"]'
TITLE_LINK = '[data-qa="serp-item__title"]'
EMPLOYER = '[data-qa="vacancy-serp__vacancy-employer"]'
COMPENSATION = '[data-qa="vacancy-serp__vacancy-compensation"]'
SNIPPET_REQ = '[data-qa="vacancy-serp__vacancy_snippet_requirement"]'
SNIPPET_RESP = '[data-qa="vacancy-serp__vacancy_snippet_responsibility"]'
REMOTE_LABEL = '[data-qa="vacancy-label-remote-work-schedule"]'
# Любая ссылка на вакансию — запасной способ достать id
VACANCY_LINK_ANY = 'a[href*="/vacancy/"]'

_VACANCY_ID_RE = re.compile(r"/vacancy/(\d+)")
_DIGITS_RE = re.compile(r"\d[\d\s ]*")


class BrowserSearch:
    """Скрейпинг поиска hh.ru через уже открытую страницу браузера."""

    def __init__(self, page: Page) -> None:
        self._page = page

    async def search(self, cfg: SearchConfig) -> list[dict[str, Any]]:
        queries = cfg.text if isinstance(cfg.text, list) else [cfg.text]
        items: dict[str, dict[str, Any]] = {}
        for query in queries:
            before = len(items)
            await self._search_one(query, cfg, items)
            logger.info("Запрос «{}»: +{} новых (всего {})", query, len(items) - before, len(items))
            await asyncio.sleep(random.uniform(*PAGE_PAUSE_RANGE))
        return list(items.values())

    async def _search_one(
        self, query: str, cfg: SearchConfig, items: dict[str, dict[str, Any]]
    ) -> None:
        for page_num in range(MAX_PAGES):
            url = self._build_url(query, cfg, page_num)
            await self._page.goto(url, wait_until="domcontentloaded")
            try:
                await self._page.locator(CARD).first.wait_for(state="visible", timeout=8_000)
            except PlaywrightTimeoutError:
                # нет карточек — либо конец выдачи, либо изменились селекторы
                if page_num == 0:
                    logger.warning(
                        "На странице поиска «{}» не найдено карточек вакансий "
                        "(возможно, hh изменил вёрстку или требуется вход)", query
                    )
                break

            cards = self._page.locator(CARD)
            count = await cards.count()
            if count == 0:
                break
            for i in range(count):
                parsed = await self._parse_card(cards.nth(i))
                if parsed:
                    items[parsed["id"]] = parsed

            # есть ли следующая страница
            if not await self._page.locator('[data-qa="pager-next"]').count():
                break
            await asyncio.sleep(random.uniform(*PAGE_PAUSE_RANGE))

    @staticmethod
    def _build_url(query: str, cfg: SearchConfig, page_num: int) -> str:
        params: dict[str, Any] = {
            "text": query,
            "search_field": cfg.search_field,
            "period": cfg.period,
            "page": page_num,
            "items_on_page": 50,
        }
        if cfg.experience:
            params["experience"] = cfg.experience
        if cfg.area is not None:
            params["area"] = cfg.area
        if cfg.schedule:
            params["schedule"] = cfg.schedule
        if cfg.only_with_salary:
            params["only_with_salary"] = "true"
        return f"{SEARCH_URL}?{urlencode(params)}"

    async def _parse_card(self, card) -> dict[str, Any] | None:
        href = await self._first_attr(card, TITLE_LINK, "href") or await self._first_attr(
            card, VACANCY_LINK_ANY, "href"
        )
        if not href:
            return None
        match = _VACANCY_ID_RE.search(href)
        if not match:
            return None
        vacancy_id = match.group(1)

        name = await self._first_text(card, TITLE_LINK)
        employer = await self._first_text(card, EMPLOYER)
        compensation = await self._first_text(card, COMPENSATION)
        requirement = await self._first_text(card, SNIPPET_REQ)
        responsibility = await self._first_text(card, SNIPPET_RESP)
        is_remote = bool(await card.locator(REMOTE_LABEL).count())

        return {
            "id": vacancy_id,
            "name": name,
            "employer": {"name": employer},
            "alternate_url": f"https://hh.ru/vacancy/{vacancy_id}",
            "salary": _parse_salary(compensation),
            "snippet": {"requirement": requirement, "responsibility": responsibility},
            "schedule": {"id": "remote"} if is_remote else None,
            "type": None,
            "archived": False,
        }

    @staticmethod
    async def _first_text(card, selector: str) -> str:
        loc = card.locator(selector).first
        if await loc.count():
            return (await loc.inner_text()).strip()
        return ""

    @staticmethod
    async def _first_attr(card, selector: str, attr: str) -> str:
        loc = card.locator(selector).first
        if await loc.count():
            return (await loc.get_attribute(attr)) or ""
        return ""


def _parse_salary(text: str) -> dict[str, Any] | None:
    """Грубо парсит строку компенсации hh в {from, to, currency}."""
    if not text:
        return None
    lowered = text.lower()
    currency = "RUR" if ("₽" in text or "руб" in lowered) else None
    if currency is None:
        return None  # не рубли — скоринг зарплату проигнорирует
    numbers = [
        int(re.sub(r"[\s ]", "", m.group())) for m in _DIGITS_RE.finditer(text)
    ]
    numbers = [n for n in numbers if n >= 1000]  # отсечь мусор вроде "2 месяца"
    if not numbers:
        return None
    salary: dict[str, Any] = {"currency": currency}
    if "от" in lowered and "до" not in lowered:
        salary["from"] = numbers[0]
    elif "до" in lowered and "от" not in lowered:
        salary["to"] = numbers[0]
    elif len(numbers) >= 2:
        salary["from"], salary["to"] = numbers[0], numbers[1]
    else:
        salary["from"] = numbers[0]
    return salary
