"""Режим B: отклики через Playwright с сохранённой сессией (storage_state).

Селекторы hh.ru вынесены в константы — при изменении вёрстки сайта
обновлять нужно только их. Любая капча/редирект на проверку — немедленная
остановка запуска (CaptchaDetectedError), попыток обхода нет.
"""
from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import Any

from loguru import logger
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from src.appliers.base import Applier, ApplyResult, CaptchaDetectedError
from src.config import BrowserConfig
from src.cover_letter import CoverLetterGenerator
from src.models import ApplyStatus

# --- Селекторы hh.ru (могут меняться при обновлении вёрстки) ---------------
APPLY_BUTTON = '[data-qa="vacancy-response-link-top"]'
RELOCATION_CONFIRM = '[data-qa="relocation-warning-confirm"]'
LETTER_TOGGLE = '[data-qa="vacancy-response-letter-toggle"]'
LETTER_INPUT = 'textarea[data-qa="vacancy-response-popup-form-letter-input"]'
SUBMIT_BUTTON = '[data-qa="vacancy-response-submit-popup"]'
ALREADY_APPLIED = '[data-qa="vacancy-response-link-view-topic"]'
CAPTCHA_ELEMENT = 'img[alt*="captcha" i], iframe[src*="captcha" i], input[name="captchaText"]'
# Маркеры в URL, означающие редирект на проверку/логин
CAPTCHA_URL_MARKERS = ("captcha", "showcaptcha", "/account/login")
# Форма отклика (попап или отдельная страница) — область поиска вопросов
RESPONSE_FORM = f'form:has({SUBMIT_BUTTON})'
# Вопросы с вариантами выбора автоматизировать нельзя -> manual_review
CHOICE_INPUTS = 'input[type="radio"], input[type="checkbox"], select'

# Случайные задержки между действиями внутри страницы
ACTION_PAUSE_RANGE = (1.0, 3.0)
DEFAULT_TIMEOUT_MS = 10_000


class BrowserApplier(Applier):
    def __init__(
        self,
        cfg: BrowserConfig,
        answers: CoverLetterGenerator | None = None,
    ) -> None:
        self._cfg = cfg
        # Генератор ответов на вопросы работодателя; None -> вопросы в manual
        self._answers = answers
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    async def start(self) -> None:
        state_path = Path(self._cfg.storage_state)
        if not state_path.exists():
            raise RuntimeError(
                f"Не найден файл сессии {state_path}. "
                "Сначала выполни: python main.py login"
            )
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=self._cfg.headless)
        self._context = await self._browser.new_context(storage_state=str(state_path))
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

    async def apply(self, vacancy: dict[str, Any], message: str) -> ApplyResult:
        page = self._page
        assert page is not None, "BrowserApplier.start() не вызван"

        url = vacancy.get("alternate_url") or f"https://hh.ru/vacancy/{vacancy['id']}"
        await page.goto(url, wait_until="domcontentloaded")
        await self._pause()
        await self._ensure_no_captcha(page)

        if await page.locator(ALREADY_APPLIED).count():
            return ApplyResult(ApplyStatus.SKIPPED, "already_applied_on_site")

        button = page.locator(APPLY_BUTTON).first
        try:
            await button.wait_for(state="visible", timeout=5_000)
        except PlaywrightTimeoutError:
            return ApplyResult(ApplyStatus.MANUAL, "apply_button_not_found")

        await button.click()
        await self._pause()
        await self._ensure_no_captcha(page)

        # Предупреждение «вакансия в другой стране/городе»
        relocation = page.locator(RELOCATION_CONFIRM)
        if await relocation.count():
            await relocation.first.click()
            await self._pause()

        # Поле сопроводительного может быть спрятано за тогглом
        toggle = page.locator(LETTER_TOGGLE)
        if await toggle.count():
            await toggle.first.click()
            await self._pause()

        letter = page.locator(LETTER_INPUT)
        if await letter.count():
            await letter.first.fill(message)
            await self._pause()

        # Вопросы работодателя в форме отклика: свободные текстовые поля
        # заполняем ответами Claude, вопросы с вариантами выбора — в manual
        qa_note = ""
        questions_result = await self._handle_questions(page, vacancy)
        if isinstance(questions_result, ApplyResult):
            return questions_result
        qa_note = questions_result

        submit = page.locator(SUBMIT_BUTTON)
        if await submit.count():
            await submit.first.click()
            await self._pause()

        await self._ensure_no_captcha(page)

        # Подтверждение: на странице появляется ссылка «смотреть отклик»
        try:
            await page.locator(ALREADY_APPLIED).first.wait_for(
                state="visible", timeout=7_000
            )
            return ApplyResult(ApplyStatus.APPLIED, note=qa_note)
        except PlaywrightTimeoutError:
            logger.warning("Отклик на {} не подтверждён на странице — проверь руками", url)
            return ApplyResult(ApplyStatus.MANUAL, "submit_not_confirmed", note=qa_note)

    async def _handle_questions(
        self, page: Page, vacancy: dict[str, Any]
    ) -> ApplyResult | str:
        """Заполняет текстовые вопросы работодателя в форме отклика.

        Возвращает строку с заметкой «вопрос/ответ» (пустую, если вопросов нет)
        либо ApplyResult(MANUAL, ...), когда автоматизировать нельзя.
        """
        form = page.locator(RESPONSE_FORM).first
        if not await form.count():
            return ""

        if await form.locator(CHOICE_INPUTS).count():
            logger.info("В форме отклика вопросы с вариантами ответа — в manual_review")
            return ApplyResult(ApplyStatus.MANUAL, "questions_with_choices")

        notes: list[str] = []
        textareas = form.locator("textarea:visible")
        for i in range(await textareas.count()):
            field = textareas.nth(i)
            data_qa = (await field.get_attribute("data-qa")) or ""
            if "letter" in data_qa:
                continue  # поле сопроводительного уже заполнено
            if (await field.input_value()).strip():
                continue
            # Текст вопроса — из ближайшего контейнера поля
            question = await field.evaluate(
                "n => { const c = n.closest('fieldset, label, div');"
                " return c ? c.innerText.trim() : ''; }"
            )
            question = (question or "Вопрос работодателя (текст не распознан)")[:500]
            if self._answers is None:
                return ApplyResult(ApplyStatus.MANUAL, "questions_need_answer")
            answer = await self._answers.answer_question(vacancy, question)
            if not answer:
                return ApplyResult(ApplyStatus.MANUAL, "questions_no_answer")
            await field.fill(answer)
            await self._pause()
            logger.info("Ответ на вопрос работодателя: {}...", question[:80])
            notes.append(f"Вопрос: {question}\nОтвет: {answer}")
        return "\n\n".join(notes)

    @staticmethod
    async def _pause() -> None:
        await asyncio.sleep(random.uniform(*ACTION_PAUSE_RANGE))

    @staticmethod
    async def _ensure_no_captcha(page: Page) -> None:
        current_url = page.url.lower()
        if any(marker in current_url for marker in CAPTCHA_URL_MARKERS):
            raise CaptchaDetectedError(f"Редирект на проверку/логин: {page.url}")
        if await page.locator(CAPTCHA_ELEMENT).count():
            raise CaptchaDetectedError(f"Капча на странице {page.url}")
