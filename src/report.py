"""Отчёт по запуску, выгрузка manual_review.csv, команды stats и manual."""
from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import func, select

from src.models import Application, ApplyStatus, SessionFactory


@dataclass(slots=True)
class ManualItem:
    vacancy_id: str
    name: str
    employer: str
    url: str
    reason: str


@dataclass(slots=True)
class RunReport:
    found: int = 0
    applied: int = 0
    errors: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    manual: list[ManualItem] = field(default_factory=list)
    scores: list[int] = field(default_factory=list)

    def add_manual(self, vacancy: dict[str, Any], reason: str) -> None:
        self.manual.append(
            ManualItem(
                vacancy_id=str(vacancy.get("id", "")),
                name=vacancy.get("name") or "",
                employer=(vacancy.get("employer") or {}).get("name") or "",
                url=vacancy.get("alternate_url") or "",
                reason=reason,
            )
        )

    def log_summary(self, dry_run: bool) -> None:
        prefix = "[dry-run] " if dry_run else ""
        logger.info("{}=== Итоги запуска ===", prefix)
        logger.info("{}Найдено вакансий:        {}", prefix, self.found)
        if self.scores:
            avg = sum(self.scores) / len(self.scores)
            logger.info(
                "{}Скор кандидатов:         средний {:.0f}, макс {}, мин {}",
                prefix, avg, max(self.scores), min(self.scores),
            )
        logger.info("{}Откликнулись:            {}", prefix, self.applied)
        logger.info("{}В manual_review:         {}", prefix, len(self.manual))
        logger.info("{}Пропущено:               {}", prefix, sum(self.skipped.values()))
        for reason, count in self.skipped.most_common():
            logger.info("{}  - {}: {}", prefix, reason, count)
        if self.errors:
            logger.warning("{}Ошибок: {}", prefix, self.errors)


def export_manual_csv(items: list[ManualItem], path: Path) -> None:
    if not items:
        return
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["name", "employer", "url", "reason"])
        for item in items:
            writer.writerow([item.name, item.employer, item.url, item.reason])
    logger.info("manual_review: {} вакансий выгружено в {}", len(items), path)


def show_stats(session_factory: SessionFactory) -> None:
    day_start = datetime.combine(date.today(), time.min)
    with session_factory() as session:
        total_rows = session.execute(
            select(Application.status, func.count()).group_by(Application.status)
        ).all()
        today_rows = session.execute(
            select(Application.status, func.count())
            .where(Application.created_at >= day_start)
            .group_by(Application.status)
        ).all()
        state_rows = session.execute(
            select(Application.negotiation_state, func.count())
            .where(Application.status == ApplyStatus.APPLIED.value)
            .where(Application.negotiation_state != "")
            .group_by(Application.negotiation_state)
        ).all()

    total = dict(total_rows)
    today = dict(today_rows)
    statuses = [s.value for s in ApplyStatus]

    print("Статистика откликов")
    print(f"{'статус':<10}{'сегодня':>10}{'всего':>10}")
    for status in statuses:
        print(f"{status:<10}{today.get(status, 0):>10}{total.get(status, 0):>10}")
    print(f"{'итого':<10}{sum(today.values()):>10}{sum(total.values()):>10}")

    if state_rows:
        applied_total = total.get(ApplyStatus.APPLIED.value, 0)
        print("\nСтатусы переговоров (обновляются командой: python main.py sync)")
        for state, count in sorted(state_rows, key=lambda r: -r[1]):
            share = f" ({count / applied_total:.0%})" if applied_total else ""
            print(f"  {state}: {count}{share}")


def show_manual(session_factory: SessionFactory) -> None:
    with session_factory() as session:
        rows = session.scalars(
            select(Application)
            .where(Application.status == ApplyStatus.MANUAL.value)
            .order_by(Application.created_at.desc())
        ).all()

    if not rows:
        print("Список manual_review пуст.")
        return
    print(f"Вакансии для ручной обработки: {len(rows)}")
    for row in rows:
        print(f"- {row.name} | {row.employer} | {row.url} | {row.reason} | {row.created_at:%Y-%m-%d}")
