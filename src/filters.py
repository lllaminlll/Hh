"""Фильтрация вакансий: решение apply / skip / manual с причиной."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from src.config import AppConfig

Action = Literal["apply", "skip", "manual"]


@dataclass(slots=True, frozen=True)
class FilterDecision:
    action: Action
    reason: str = ""


APPLY = FilterDecision("apply")


def check_search_item(
    item: dict[str, Any],
    cfg: AppConfig,
    known_ids: set[str],
) -> FilterDecision:
    """Фильтры по данным из поисковой выдачи."""
    vacancy_id = str(item.get("id", ""))
    if vacancy_id in known_ids:
        return FilterDecision("skip", "already_applied")

    if item.get("archived"):
        return FilterDecision("skip", "archived")

    if (item.get("type") or {}).get("id") == "direct":
        # отклик только на внешнем сайте (ссылка в response_url)
        return FilterDecision("manual", "direct_response")

    if item.get("has_test"):
        return FilterDecision("manual", "has_test")

    employer = ((item.get("employer") or {}).get("name") or "").lower()
    for pattern in cfg.blacklist_companies:
        if pattern.lower() in employer:
            return FilterDecision("skip", f"blacklist_company:{pattern}")

    name = (item.get("name") or "").lower()
    for keyword in cfg.blacklist_keywords:
        if keyword.lower() in name:
            return FilterDecision("skip", f"blacklist_keyword:{keyword}")

    relations = item.get("relations") or []
    if relations:
        # got_response и т.п. — уже взаимодействовали с вакансией
        return FilterDecision("skip", f"relations:{','.join(map(str, relations))}")

    return APPLY


def check_details(details: dict[str, Any]) -> FilterDecision:
    """Дополнительные фильтры по полной карточке вакансии."""
    if details.get("archived"):
        return FilterDecision("skip", "archived")

    if (details.get("type") or {}).get("id") == "direct":
        return FilterDecision("manual", "direct_response")

    test = details.get("test") or {}
    if details.get("has_test") or test.get("required"):
        return FilterDecision("manual", "test_required")

    relations = details.get("relations") or []
    if relations:
        return FilterDecision("skip", f"relations:{','.join(map(str, relations))}")

    return APPLY
