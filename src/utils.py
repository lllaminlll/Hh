"""Общие утилиты: backoff при 429, чистка HTML."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable

import httpx
from loguru import logger

# 30с -> 60с -> 120с, после чего запуск останавливается
BACKOFF_DELAYS: tuple[float, ...] = (30.0, 60.0, 120.0)

_TAG_RE = re.compile(r"<[^>]+>")


class RateLimitExhaustedError(Exception):
    """hh.ru продолжает отдавать 429 после всех повторов — запуск нужно остановить."""


async def request_with_backoff(
    send: Callable[[], Awaitable[httpx.Response]],
    delays: tuple[float, ...] = BACKOFF_DELAYS,
) -> httpx.Response:
    """Выполняет запрос; при 429 повторяет с экспоненциальной паузой."""
    for delay in delays:
        response = await send()
        if response.status_code != 429:
            return response
        logger.warning("429 от hh.ru — пауза {:.0f} с перед повтором", delay)
        await asyncio.sleep(delay)
    response = await send()
    if response.status_code == 429:
        raise RateLimitExhaustedError("hh.ru отдаёт 429 после всех повторов")
    return response


def strip_html(text: str | None) -> str:
    """Убирает HTML-теги (в т.ч. <highlighttext> из сниппетов hh)."""
    if not text:
        return ""
    return _TAG_RE.sub("", text).strip()
