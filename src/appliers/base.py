"""Общий интерфейс отправки откликов: ApiApplier и BrowserApplier."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from src.models import ApplyStatus


@dataclass(slots=True, frozen=True)
class ApplyResult:
    status: ApplyStatus
    reason: str = ""
    # Дополнение к отправленному сообщению (например, ответы на вопросы
    # работодателя) — сохраняется в журнал вместе с письмом
    note: str = ""


class StopRunError(Exception):
    """Фатальная ошибка — запуск нужно остановить целиком."""


class ApplyForbiddenError(StopRunError):
    """403 на POST /negotiations: API откликов недоступен для аккаунта."""


class CaptchaDetectedError(StopRunError):
    """Капча/проверка в браузере: немедленная остановка, обход не делаем."""


class Applier(ABC):
    """Отправка отклика на вакансию. Реализации: api и browser."""

    async def start(self) -> None:  # noqa: B027 — переопределяется по необходимости
        """Инициализация ресурсов (HTTP-клиент, браузер)."""

    async def close(self) -> None:  # noqa: B027
        """Освобождение ресурсов."""

    @abstractmethod
    async def apply(self, vacancy: dict[str, Any], message: str) -> ApplyResult:
        """Откликается на вакансию с сопроводительным письмом."""
