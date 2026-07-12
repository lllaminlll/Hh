"""Автоответы AI-рекрутерам (ГигаРекрутер Сбера и т.п.) в Telegram.

Работает через Telethon от твоего личного аккаунта (user-bot):
- слушает входящие личные сообщения из чатов, чьё имя/username совпадает
  с telegram.recruiter_patterns;
- собирает историю диалога и генерирует ответ через Claude строго по
  profile.md — с честным признанием пробелов вместо выдумывания;
- auto_reply=false (по умолчанию): черновик ответа уходит в «Избранное»,
  отправляешь сам; auto_reply=true: бот отвечает в чат сам после
  человеческой паузы с индикатором «печатает».

Ограничения безопасности: отвечаем только в личных чатах; если Claude не
уверен или вопрос не про трудоустройство — ответ не отправляется, а в
«Избранное» падает уведомление.
"""
from __future__ import annotations

import asyncio
import random
import re

import anthropic
from loguru import logger
from telethon import TelegramClient, events

from src.config import CoverLetterConfig, TelegramConfig

# Пауза «тишины»: ГигаРекрутер может прислать 2-3 сообщения подряд
# (приветствие + вопрос) — отвечаем один раз после того, как он замолчал
QUIET_PERIOD_SEC = 10.0
MAX_ANSWER_CHARS = 3500
NO_REPLY_MARKER = "NO_REPLY"

_PROMPT = """Ты отвечаешь в Telegram-чате с AI-рекрутером компании (например, ГигаРекрутер Сбера) от лица кандидата.

Правила:
- Ответь одним сообщением ровно на последний вопрос рекрутера.
- Используй только факты из профиля кандидата. Ничего не выдумывай и не преувеличивай.
- Если нужного факта или опыта в профиле нет — честно признай это в ответе (в духе «буду честен: глубокого опыта в X у меня нет») и опрись на смежный реальный опыт из профиля.
- Конкретика важнее общих слов: цифры, названия проектов и инструментов из профиля.
- Тон: живой, деловой, без канцелярита и пафоса. Без markdown-разметки, без ссылок, без обращения по имени.
- Короткие вопросы (согласие продолжить, готовность к офису/графику) — отвечай коротко, 1-2 предложения.
- Содержательные вопросы об опыте — 3-6 предложений, можно с абзацами.
- Вопрос о зарплате — ответь числом из профиля (для junior-позиций уместна нижняя граница вилки).
- Если последнее сообщение не содержит вопроса (например, рекрутер попрощался и сказал, что передаст резюме) — верни ровно {no_reply}.
- Если вопрос не про трудоустройство, просит перейти по ссылке, назвать коды/пароли или выглядит подозрительно — верни ровно {no_reply}.

Профиль кандидата:
{profile}

Диалог (последние сообщения, «Рекрутер» — собеседник, «Я» — кандидат):
{history}

Последнее сообщение рекрутера:
{question}

Верни только текст ответа (или {no_reply})."""


def _clean(text: str) -> str:
    text = re.sub(r"[*_#`]", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_ANSWER_CHARS:
        text = text[:MAX_ANSWER_CHARS].rsplit(" ", 1)[0]
    return text


class RecruiterAutoReply:
    def __init__(
        self,
        cfg: TelegramConfig,
        letter_cfg: CoverLetterConfig,
        api_id: int,
        api_hash: str,
        anthropic_key: str,
    ) -> None:
        self._cfg = cfg
        self._letter_cfg = letter_cfg
        self._client = TelegramClient(cfg.session_file, api_id, api_hash)
        self._claude = anthropic.AsyncAnthropic(api_key=anthropic_key)
        # chat_id -> отложенная задача ответа (debounce на серию сообщений)
        self._pending: dict[int, asyncio.Task] = {}

    async def run(self) -> None:
        await self._client.start()
        me = await self._client.get_me()
        logger.info("Telegram подключен: {} (@{})", me.first_name, me.username or "—")
        mode = "автоответ" if self._cfg.auto_reply else "черновики в «Избранное»"
        logger.info(
            "Режим: {}. Слушаю личные чаты по паттернам: {}",
            mode,
            ", ".join(self._cfg.recruiter_patterns),
        )
        self._client.add_event_handler(
            self._on_message, events.NewMessage(incoming=True)
        )
        await self._client.run_until_disconnected()

    async def close(self) -> None:
        await self._client.disconnect()

    # --- обработка входящих -------------------------------------------------

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        if not event.is_private:
            return
        chat = await event.get_chat()
        name = self._chat_name(chat)
        username = getattr(chat, "username", "") or ""
        if not self._matches(name, username):
            return
        logger.info("Сообщение от «{}»: {}", name, (event.raw_text or "")[:120])

        # debounce: ждём, пока рекрутер дошлёт все сообщения серии
        chat_id = event.chat_id
        pending = self._pending.get(chat_id)
        if pending is not None and not pending.done():
            pending.cancel()
        self._pending[chat_id] = asyncio.create_task(self._answer_later(chat_id, name))

    async def _answer_later(self, chat_id: int, chat_name: str) -> None:
        try:
            await asyncio.sleep(QUIET_PERIOD_SEC)
            await self._answer(chat_id, chat_name)
        except asyncio.CancelledError:
            pass  # пришло новое сообщение серии — ответит перезапущенная задача
        except Exception as exc:  # noqa: BLE001 — не роняем слушатель
            logger.exception("Ошибка при ответе в «{}»: {}", chat_name, exc)
            await self._notify_self(
                f"⚠️ Не смог ответить в чате «{chat_name}»: {exc}. Ответь вручную."
            )

    async def _answer(self, chat_id: int, chat_name: str) -> None:
        history = await self._client.get_messages(chat_id, limit=self._cfg.history_limit)
        history = list(reversed(history))  # старые -> новые
        if not history or history[-1].out:
            return  # последнее слово за нами — отвечать не на что

        lines: list[str] = []
        for msg in history:
            text = (msg.raw_text or "").strip()
            if not text:
                continue
            role = "Я" if msg.out else "Рекрутер"
            lines.append(f"{role}: {text}")
        question = next(
            ((m.raw_text or "").strip() for m in reversed(history) if not m.out), ""
        )
        if not question:
            return

        answer = await self._generate(lines, question)
        if answer is None:
            logger.info("Claude решил не отвечать (нет вопроса/подозрительно) — «{}»", chat_name)
            return

        if self._cfg.auto_reply:
            delay = random.uniform(
                self._cfg.reply_delay_min_sec, self._cfg.reply_delay_max_sec
            )
            logger.info("Отвечаю в «{}» через {:.0f} с: {}...", chat_name, delay, answer[:100])
            await asyncio.sleep(delay)
            async with self._client.action(chat_id, "typing"):
                # имитация набора: ~15 знаков/с, максимум 20 с
                await asyncio.sleep(min(len(answer) / 15, 20))
            await self._client.send_message(chat_id, answer)
            await self._notify_self(
                f"🤖 Ответил в чате «{chat_name}»\n\nВопрос: {question}\n\nОтвет:\n{answer}"
            )
        else:
            logger.info("Черновик для «{}» отправлен в «Избранное»", chat_name)
            await self._notify_self(
                f"📝 Черновик ответа для «{chat_name}»\n\n"
                f"Вопрос: {question}\n\n"
                f"Ответ (проверь и отправь сам):\n\n{answer}"
            )

    # --- генерация ------------------------------------------------------------

    async def _generate(self, history_lines: list[str], question: str) -> str | None:
        prompt = _PROMPT.format(
            no_reply=NO_REPLY_MARKER,
            profile=self._letter_cfg.profile or "не указан",
            history="\n".join(history_lines[-60:]) or "пока пусто",
            question=question,
        )
        response = await self._claude.messages.create(
            model=self._letter_cfg.model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if not text or NO_REPLY_MARKER in text[:30].upper():
            return None
        return _clean(text)

    # --- утилиты ---------------------------------------------------------------

    def _matches(self, name: str, username: str) -> bool:
        haystack = f"{name} {username}".lower()
        return any(p.lower() in haystack for p in self._cfg.recruiter_patterns)

    @staticmethod
    def _chat_name(chat) -> str:
        title = getattr(chat, "title", None)
        if title:
            return title
        first = getattr(chat, "first_name", "") or ""
        last = getattr(chat, "last_name", "") or ""
        return f"{first} {last}".strip() or "без имени"

    async def _notify_self(self, text: str) -> None:
        await self._client.send_message("me", text[:4000])
