"""Клиент api.hh.ru: поиск вакансий с пагинацией и получение деталей."""
from __future__ import annotations

import asyncio
from typing import Any

import httpx
from loguru import logger

from src.config import SearchConfig
from src.utils import request_with_backoff

API_BASE = "https://api.hh.ru"
PER_PAGE = 100
# hh не отдаёт результаты глубже 2000 (page * per_page)
MAX_DEPTH = 2000
PAGE_PAUSE_SEC = 0.5


class HHClient:
    """Асинхронный клиент публичного API hh.ru."""

    def __init__(self, user_agent: str, access_token: str | None = None) -> None:
        # User-Agent обязателен: без него hh отдаёт 400
        headers = {"User-Agent": user_agent}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        self._http = httpx.AsyncClient(base_url=API_BASE, headers=headers, timeout=30.0)

    async def close(self) -> None:
        await self._http.aclose()

    async def search_vacancies(self, cfg: SearchConfig) -> list[dict[str, Any]]:
        """Собирает вакансии по всем запросам из конфига, с дедупликацией."""
        queries = cfg.text if isinstance(cfg.text, list) else [cfg.text]
        items: dict[str, dict[str, Any]] = {}
        for query in queries:
            before = len(items)
            await self._search_one(query, cfg, items)
            logger.info("Запрос «{}»: +{} новых (всего {})", query, len(items) - before, len(items))
            await asyncio.sleep(PAGE_PAUSE_SEC)
        return list(items.values())

    async def _search_one(
        self,
        query: str,
        cfg: SearchConfig,
        items: dict[str, dict[str, Any]],
    ) -> None:
        """Один поисковый запрос с пагинацией; результаты кладёт в items."""
        params: dict[str, Any] = {
            "text": query,
            "search_field": cfg.search_field,
            "period": cfg.period,
            "per_page": PER_PAGE,
            "only_with_salary": str(cfg.only_with_salary).lower(),
        }
        if cfg.experience:
            params["experience"] = cfg.experience
        if cfg.area is not None:
            params["area"] = cfg.area
        if cfg.schedule:
            params["schedule"] = cfg.schedule
        if cfg.salary is not None:
            params["salary"] = cfg.salary

        page = 0
        while True:
            async def send(p: int = page) -> httpx.Response:
                return await self._http.get("/vacancies", params={**params, "page": p})

            response = await request_with_backoff(send)
            response.raise_for_status()
            data = response.json()
            for item in data.get("items", []):
                items[str(item["id"])] = item

            pages = int(data.get("pages", 0))
            logger.debug("Страница {}/{} — всего собрано {}", page + 1, pages, len(items))
            page += 1
            if page >= pages or page * PER_PAGE >= MAX_DEPTH:
                break
            await asyncio.sleep(PAGE_PAUSE_SEC)

    async def vacancy_details(self, vacancy_id: str) -> dict[str, Any]:
        """Полная карточка вакансии (test.required, key_skills, description)."""
        async def send() -> httpx.Response:
            return await self._http.get(f"/vacancies/{vacancy_id}")

        response = await request_with_backoff(send)
        response.raise_for_status()
        return response.json()

    async def list_negotiations(self) -> list[dict[str, Any]]:
        """Все переговоры соискателя (GET /negotiations) — для синка статусов."""
        items: list[dict[str, Any]] = []
        page = 0
        while True:
            async def send(p: int = page) -> httpx.Response:
                return await self._http.get(
                    "/negotiations", params={"page": p, "per_page": PER_PAGE}
                )

            response = await request_with_backoff(send)
            response.raise_for_status()
            data = response.json()
            items.extend(data.get("items", []))
            page += 1
            if page >= int(data.get("pages", 0)):
                break
            await asyncio.sleep(PAGE_PAUSE_SEC)
        return items
