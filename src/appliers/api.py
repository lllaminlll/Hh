"""Режим A: отклики через официальный API (POST /negotiations)."""
from __future__ import annotations

from typing import Any

import httpx
from loguru import logger

from src.appliers.base import Applier, ApplyForbiddenError, ApplyResult
from src.models import ApplyStatus
from src.search import API_BASE
from src.utils import request_with_backoff


class ApiApplier(Applier):
    def __init__(self, user_agent: str, access_token: str, resume_id: str) -> None:
        self._user_agent = user_agent
        self._access_token = access_token
        self._resume_id = resume_id
        self._http: httpx.AsyncClient | None = None

    async def start(self) -> None:
        self._http = httpx.AsyncClient(
            base_url=API_BASE,
            headers={
                "User-Agent": self._user_agent,
                "Authorization": f"Bearer {self._access_token}",
            },
            timeout=30.0,
        )

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def apply(self, vacancy: dict[str, Any], message: str) -> ApplyResult:
        assert self._http is not None, "ApiApplier.start() не вызван"
        vacancy_id = str(vacancy["id"])

        async def send() -> httpx.Response:
            assert self._http is not None
            # multipart/form-data: httpx собирает multipart, если поля переданы
            # через files в форме (None, value)
            return await self._http.post(
                "/negotiations",
                files={
                    "vacancy_id": (None, vacancy_id),
                    "resume_id": (None, self._resume_id),
                    "message": (None, message),
                },
            )

        response = await request_with_backoff(send)

        if response.status_code in (200, 201, 204):
            return ApplyResult(ApplyStatus.APPLIED)

        if response.status_code == 403:
            logger.warning(
                "API откликов недоступен (403 на POST /negotiations). "
                "Переключись на mode: browser в config.yaml"
            )
            raise ApplyForbiddenError("403 на POST /negotiations")

        if response.status_code == 400:
            reason = self._error_text(response)
            logger.info("400 на отклик {}: {} — переносим в manual_review", vacancy_id, reason)
            return ApplyResult(ApplyStatus.MANUAL, f"api_400:{reason}")

        return ApplyResult(ApplyStatus.ERROR, f"http_{response.status_code}")

    @staticmethod
    def _error_text(response: httpx.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            return response.text[:200]
        if isinstance(data, dict):
            errors = data.get("errors")
            if isinstance(errors, list) and errors:
                parts = [
                    str(e.get("value") or e.get("type") or e) for e in errors if isinstance(e, dict)
                ]
                if parts:
                    return ";".join(parts)
            return str(data.get("description") or data)[:200]
        return str(data)[:200]
