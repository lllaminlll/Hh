"""Общий Playwright-сеанс под сохранённой сессией hh.ru.

Один браузер на весь запуск: и поиск вакансий (через сайт hh.ru, в обход
api.hh.ru), и отклики работают в одном контексте с одними cookies.
Здесь же — антидетект (случайные UA/viewport, человекоподобный ввод).
"""
from __future__ import annotations

import asyncio
import random
from pathlib import Path

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from src.config import BrowserConfig

DEFAULT_TIMEOUT_MS = 15_000

# --- Антидетект -----------------------------------------------------------
USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
)
VIEWPORTS = (
    {"width": 1920, "height": 1080},
    {"width": 1536, "height": 864},
    {"width": 1440, "height": 900},
    {"width": 1366, "height": 768},
)
TYPE_WORD_PAUSE_RANGE = (0.02, 0.09)


async def human_type(locator, text: str) -> None:
    """Печатает текст по словам со случайными паузами (антидетект)."""
    await locator.click()
    words = text.split(" ")
    for i, word in enumerate(words):
        chunk = word if i == len(words) - 1 else word + " "
        await locator.press_sequentially(chunk, delay=random.uniform(20, 60))
        await asyncio.sleep(random.uniform(*TYPE_WORD_PAUSE_RANGE))


class BrowserSession:
    """Владеет Playwright/браузером/контекстом; отдаёт общую страницу."""

    def __init__(self, cfg: BrowserConfig) -> None:
        self._cfg = cfg
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    @property
    def page(self) -> Page:
        assert self._page is not None, "BrowserSession.start() не вызван"
        return self._page

    async def start(self) -> None:
        state_path = Path(self._cfg.storage_state)
        if not state_path.exists():
            raise RuntimeError(
                f"Не найден файл сессии {state_path}. Сначала выполни: python main.py login"
            )
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=self._cfg.headless)
        # UA и viewport выбираются случайно, но фиксируются на весь запуск
        self._context = await self._browser.new_context(
            storage_state=str(state_path),
            user_agent=random.choice(USER_AGENTS),
            viewport=random.choice(VIEWPORTS),
        )
        self._page = await self._context.new_page()
        self._page.set_default_timeout(DEFAULT_TIMEOUT_MS)

    async def close(self) -> None:
        if self._context is not None:
            await self._context.close()
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._playwright = self._browser = self._context = self._page = None
