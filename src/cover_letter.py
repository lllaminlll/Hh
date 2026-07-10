"""Генерация сопроводительных писем через Claude + санитайзер.

Правило антибана hh: никаких ссылок в письмах. Санитайзер вырезает URL,
markdown-разметку и обрезает текст до лимита в любом случае — и после
генерации Claude, и для шаблона.
"""
from __future__ import annotations

import re
from typing import Any

import anthropic
from loguru import logger

from src.config import CoverLetterConfig
from src.utils import strip_html

# http(s)://..., www...., и «голые» домены вида example.ru/path
_URL_RE = re.compile(
    r"(?i)\b(?:https?://|www\.)\S+"
    r"|\b[a-z0-9][a-z0-9.-]*\.(?:ru|com|net|org|io|dev|me|su)(?:/\S*)?\b"
)
_MARKDOWN_RE = re.compile(r"[*_#`]")
_MAX_DESCRIPTION_CHARS = 1500

_PROMPT_TEMPLATE = """Напиши короткое сопроводительное письмо для отклика на вакансию на hh.ru.

Требования к письму:
- 3-5 предложений, конкретное, без воды;
- без ссылок (никаких URL), без markdown, без списков;
- без обращения по имени и без темы письма;
- на русском языке.

Вакансия: {name}
Компания: {employer}
Требования и описание: {description}
Ключевые навыки: {skills}

Мой профиль: {profile}

В ответе верни только текст письма, без пояснений."""

_QUESTION_PROMPT_TEMPLATE = """Я откликаюсь на вакансию на hh.ru, работодатель задал вопрос в форме отклика.
Ответь на вопрос от моего лица.

Требования к ответу:
- 1-3 предложения, по существу, без воды;
- честно, только на основе моего профиля — ничего не выдумывай;
- без ссылок (никаких URL), без markdown;
- на русском языке.

ВАЖНО: если в профиле нет информации, чтобы честно ответить на вопрос
(например, спрашивают зарплатные ожидания или сроки выхода, а в профиле их
нет или стоит пометка «заполни»), верни ровно одно слово: NO_DATA

Вакансия: {name}
Вопрос работодателя: {question}
Мой профиль: {profile}

В ответе верни только текст ответа (или NO_DATA), без пояснений."""

# Маркер «в профиле нет данных для честного ответа» -> вакансия в manual_review
_NO_DATA_MARKER = "NO_DATA"

_MAX_ANSWER_LENGTH = 500


def sanitize_letter(text: str, max_length: int = 1000) -> str:
    """Вырезает URL и markdown, схлопывает пробелы, обрезает до лимита."""
    text = _URL_RE.sub("", text)
    text = _MARKDOWN_RE.sub("", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > max_length:
        text = text[:max_length].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "."
    return text


class CoverLetterGenerator:
    """Claude, если доступен; иначе — fallback_template из конфига."""

    def __init__(self, cfg: CoverLetterConfig, api_key: str | None) -> None:
        self._cfg = cfg
        self._client: anthropic.AsyncAnthropic | None = None
        if cfg.use_claude:
            if api_key:
                self._client = anthropic.AsyncAnthropic(api_key=api_key)
            else:
                logger.warning(
                    "cover_letter.use_claude=true, но ANTHROPIC_API_KEY не задан — "
                    "будет использован шаблон"
                )

    async def generate(self, vacancy: dict[str, Any]) -> str:
        name = vacancy.get("name") or ""
        if self._client is not None:
            try:
                text = await self._generate_with_claude(vacancy)
                if text:
                    return sanitize_letter(text, self._cfg.max_length)
                logger.warning("Claude вернул пустой ответ — используем шаблон")
            except Exception as exc:  # noqa: BLE001 — любая ошибка API => шаблон
                logger.warning("Claude API недоступен ({}) — используем шаблон", exc)
        return sanitize_letter(
            self._cfg.fallback_template.format(vacancy_name=name),
            self._cfg.max_length,
        )

    async def answer_question(self, vacancy: dict[str, Any], question: str) -> str | None:
        """Ответ на вопрос работодателя в форме отклика.

        None — если Claude недоступен или не ответил: вакансию нужно
        отправить в manual_review, ничего не выдумываем.
        """
        if self._client is None:
            return None
        prompt = _QUESTION_PROMPT_TEMPLATE.format(
            name=vacancy.get("name") or "",
            question=question.strip()[:1000],
            profile=self._cfg.profile or "не указан",
        )
        try:
            response = await self._client.messages.create(
                model=self._cfg.model,
                max_tokens=512,  # ответ короткий (1-3 предложения)
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as exc:  # noqa: BLE001 — вопрос без ответа => manual
            logger.warning("Claude не ответил на вопрос работодателя ({})", exc)
            return None
        text = "".join(
            block.text for block in response.content if block.type == "text"
        ).strip()
        if not text:
            return None
        if _NO_DATA_MARKER in text[:40].upper():
            logger.info("В профиле нет данных для ответа на вопрос: {}...", question[:80])
            return None
        return sanitize_letter(text, _MAX_ANSWER_LENGTH)

    async def _generate_with_claude(self, vacancy: dict[str, Any]) -> str:
        assert self._client is not None
        prompt = self._build_prompt(vacancy)
        response = await self._client.messages.create(
            model=self._cfg.model,
            max_tokens=1024,  # письмо короткое (3-5 предложений)
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(
            block.text for block in response.content if block.type == "text"
        ).strip()

    def _build_prompt(self, vacancy: dict[str, Any]) -> str:
        snippet = vacancy.get("snippet") or {}
        description = strip_html(vacancy.get("description")) or " ".join(
            filter(None, (strip_html(snippet.get("requirement")), strip_html(snippet.get("responsibility"))))
        )
        skills = ", ".join(
            s.get("name", "") for s in (vacancy.get("key_skills") or [])
        )
        return _PROMPT_TEMPLATE.format(
            name=vacancy.get("name") or "",
            employer=(vacancy.get("employer") or {}).get("name") or "",
            description=description[:_MAX_DESCRIPTION_CHARS] or "не указано",
            skills=skills or "не указаны",
            profile=self._cfg.profile or "не указан",
        )
