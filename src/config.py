"""Конфигурация: config.yaml (настройки) + .env (секреты)."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from loguru import logger
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CONFIG_PATH = Path("config.yaml")


class SearchConfig(BaseModel):
    # Один запрос или список запросов (несколько целевых ролей)
    text: str | list[str]
    experience: str | None = None
    area: int | None = None
    schedule: str | None = None
    salary: int | None = None
    only_with_salary: bool = False
    search_field: str = "name"
    period: int = 7


class LimitsConfig(BaseModel):
    max_per_run: int = 50
    max_per_day: int = 120
    pause_min_sec: float = 5.0
    pause_max_sec: float = 15.0


class CoverLetterConfig(BaseModel):
    use_claude: bool = True
    model: str = "claude-sonnet-4-6"
    # Отвечать через Claude на текстовые вопросы работодателя (browser-режим).
    # Вопросы с вариантами выбора всегда уходят в manual_review.
    answer_questions: bool = True
    # Развёрнутый профиль кандидата в отдельном файле (markdown). Если файл
    # существует, его содержимое заменяет поле profile.
    profile_file: str | None = None
    profile: str = ""
    fallback_template: str = (
        "Здравствуйте! Заинтересовала ваша вакансия {vacancy_name}. "
        "Мой опыт релевантен требованиям, буду рад обсудить детали."
    )
    max_length: int = 1000


class BrowserConfig(BaseModel):
    storage_state: str = "storage_state.json"
    headless: bool = True


class AppConfig(BaseModel):
    search: SearchConfig
    resume_id: str
    mode: Literal["api", "browser"] = "api"
    user_agent: str = "hh-autoapply/1.0 (you@example.com)"
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    blacklist_companies: list[str] = Field(default_factory=list)
    blacklist_keywords: list[str] = Field(default_factory=list)
    cover_letter: CoverLetterConfig = Field(default_factory=CoverLetterConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    db_path: str = "hh_autoapply.sqlite3"
    manual_review_csv: str = "manual_review.csv"


class Secrets(BaseSettings):
    """Секреты из .env / переменных окружения."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    hh_access_token: str = ""
    anthropic_api_key: str = ""


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    if not path.exists():
        raise FileNotFoundError(f"Не найден конфиг: {path}")
    with path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    cfg = AppConfig.model_validate(raw)

    # Профиль из файла имеет приоритет над inline-полем profile
    if cfg.cover_letter.profile_file:
        profile_path = Path(cfg.cover_letter.profile_file)
        if profile_path.exists():
            cfg.cover_letter.profile = profile_path.read_text(encoding="utf-8").strip()
            logger.debug("Профиль загружен из {} ({} символов)", profile_path, len(cfg.cover_letter.profile))
        else:
            logger.warning(
                "cover_letter.profile_file указан, но файл {} не найден — "
                "используется поле profile из config.yaml",
                profile_path,
            )
    return cfg
