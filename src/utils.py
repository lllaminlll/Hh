"""Общие утилиты: HTTP-запросы с повторами, чистка HTML, парсинг дат hh."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime

import httpx
from loguru import logger

# 429: 30с -> 60с -> 120с, после чего запуск останавливается
BACKOFF_DELAYS: tuple[float, ...] = (30.0, 60.0, 120.0)
# Сетевые ошибки (обрыв соединения, таймаут): короткие повторы
NETWORK_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0)

_TAG_RE = re.compile(r"<[^>]+>")


class RateLimitExhaustedError(Exception):
    """hh.ru продолжает отдавать 429 после всех повторов — запуск нужно остановить."""


async def request_with_backoff(
    send: Callable[[], Awaitable[httpx.Response]],
    delays: tuple[float, ...] = BACKOFF_DELAYS,
    network_delays: tuple[float, ...] = NETWORK_RETRY_DELAYS,
) -> httpx.Response:
    """Выполняет запрос с повторами.

    - сетевая ошибка (httpx.TransportError) -> повтор через 2/4/8 с, затем исключение;
    - 429 -> повтор через 30/60/120 с, затем RateLimitExhaustedError.
    """
    network_left = list(network_delays)
    rate_left = list(delays)
    while True:
        try:
            response = await send()
        except httpx.TransportError as exc:
            if not network_left:
                raise
            delay = network_left.pop(0)
            logger.warning("Сетевая ошибка ({}) — повтор через {:.0f} с", exc, delay)
            await asyncio.sleep(delay)
            continue
        if response.status_code != 429:
            return response
        if not rate_left:
            raise RateLimitExhaustedError("hh.ru отдаёт 429 после всех повторов")
        delay = rate_left.pop(0)
        logger.warning("429 от hh.ru — пауза {:.0f} с перед повтором", delay)
        await asyncio.sleep(delay)


def strip_html(text: str | None) -> str:
    """Убирает HTML-теги (в т.ч. <highlighttext> из сниппетов hh)."""
    if not text:
        return ""
    return _TAG_RE.sub("", text).strip()


def parse_hh_datetime(value: str | None) -> datetime | None:
    """Парсит дату hh вида 2025-12-01T12:00:00+0300; при неудаче — None."""
    if not value:
        return None
    for parse in (
        datetime.fromisoformat,
        lambda v: datetime.strptime(v, "%Y-%m-%dT%H:%M:%S%z"),
    ):
        try:
            return parse(value).replace(tzinfo=None)
        except ValueError:
            continue
    return None
