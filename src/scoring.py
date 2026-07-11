"""Rule-based скоринг вакансий 0–100 — детерминированно, без вызовов LLM.

Идея (адаптирована из s1rry/hhautoapply под нашу задачу): в рамках дневного
лимита откликаться сначала на самые релевантные вакансии, а нерелевантные
отсеивать заранее. Скоринг работает по данным поисковой выдачи (заголовок,
сниппет, зарплата, график), деталей вакансии не требует.

Схема: обязательное совпадение заголовка -> hard-negatives -> бренды ->
зарплатный фильтр -> накопление баллов (стек, зарплата, remote, уровень).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from src.config import ScoringConfig
from src.utils import strip_html

# Веса баллов
TITLE_MATCH_POINTS = 30
STACK_POINTS_EACH = 5
STACK_POINTS_MAX = 40
SALARY_TARGET_POINTS = 15
SALARY_NEAR_POINTS = 5  # >= 70% от целевой
SALARY_NEAR_RATIO = 0.7
REMOTE_POINTS = 5


@dataclass(slots=True)
class ScoreResult:
    score: int
    is_relevant: bool
    red_flags: list[str] = field(default_factory=list)
    matched_level: str = ""


def _compile(patterns: list[str]) -> list[re.Pattern[str]]:
    return [re.compile(p, re.IGNORECASE) for p in patterns]


class VacancyScorer:
    """Компилирует регулярки один раз и оценивает вакансии."""

    def __init__(self, cfg: ScoringConfig) -> None:
        self._cfg = cfg
        self._titles = _compile(cfg.title_positives)
        self._negatives = _compile(cfg.hard_negatives)
        self._brands = _compile(cfg.brand_negatives)
        self._stack = _compile(cfg.stack_keywords)
        # level_bonus: регэксп уровня -> баллы
        self._levels = [
            (re.compile(pattern, re.IGNORECASE), points)
            for pattern, points in cfg.level_bonus.items()
        ]

    def score(self, item: dict[str, Any]) -> ScoreResult:
        title = (item.get("name") or "")
        snippet = item.get("snippet") or {}
        body = " ".join(
            filter(
                None,
                (
                    strip_html(snippet.get("requirement")),
                    strip_html(snippet.get("responsibility")),
                ),
            )
        )
        employer = (item.get("employer") or {}).get("name") or ""
        full_text = f"{title} {body} {employer}"

        # 1. Заголовок должен совпасть хотя бы с одним целевым паттерном
        if self._titles and not any(p.search(title) for p in self._titles):
            return ScoreResult(0, False, ["no_title_match"])

        # 2. Hard-negatives (заголовок + описание)
        for neg in self._negatives:
            if neg.search(f"{title} {body}"):
                return ScoreResult(0, False, [f"neg:{neg.pattern}"])

        # 3. Компании-исключения
        for brand in self._brands:
            if brand.search(full_text):
                return ScoreResult(0, False, [f"brand:{brand.pattern}"])

        # 4. Зарплатный фильтр
        salary_value = _salary_rub(item.get("salary"))
        if self._cfg.salary_floor and salary_value and salary_value < self._cfg.salary_floor:
            return ScoreResult(0, False, [f"salary_below_floor:{salary_value}"])

        # 5. Накопление баллов
        score = TITLE_MATCH_POINTS if self._titles else 0
        red_flags: list[str] = []

        stack_hits = sum(1 for p in self._stack if p.search(full_text))
        score += min(stack_hits * STACK_POINTS_EACH, STACK_POINTS_MAX)

        if self._cfg.salary_target and salary_value:
            if salary_value >= self._cfg.salary_target:
                score += SALARY_TARGET_POINTS
            elif salary_value >= self._cfg.salary_target * SALARY_NEAR_RATIO:
                score += SALARY_NEAR_POINTS

        if _is_remote(item, full_text):
            score += REMOTE_POINTS

        matched_level = ""
        for pattern, points in self._levels:
            if pattern.search(f"{title} {body}"):
                score += points
                matched_level = pattern.pattern
                break

        score = max(0, min(score, 100))
        return ScoreResult(score, score >= self._cfg.min_score, red_flags, matched_level)


def _salary_rub(salary: dict[str, Any] | None) -> int | None:
    """Ориентировочная зарплата в рублях (max из from/to), только RUR."""
    if not salary or salary.get("currency") not in (None, "RUR", "RUB"):
        return None
    values = [v for v in (salary.get("from"), salary.get("to")) if v]
    return max(values) if values else None


def _is_remote(item: dict[str, Any], full_text: str) -> bool:
    schedule = (item.get("schedule") or {}).get("id")
    if schedule == "remote":
        return True
    return bool(re.search(r"удал[её]нн|remote", full_text, re.IGNORECASE))
