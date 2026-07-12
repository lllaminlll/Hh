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


class ScoringConfig(BaseModel):
    """Rule-based скоринг вакансий 0–100: ранжирование и отсев по релевантности."""

    enabled: bool = True
    # Порог: вакансии со score ниже уходят в skip (low_score)
    min_score: int = 40
    # Минимальная зарплата (руб.); вакансия с указанной ЗП ниже — отсев
    salary_floor: int = 0
    # Желаемая зарплата для бонуса
    salary_target: int = 0
    # Регулярки заголовка целевых ролей (совпадение обязательно, +30)
    title_positives: list[str] = Field(default_factory=list)
    # Мгновенная дисквалификация при совпадении (заголовок + описание)
    hard_negatives: list[str] = Field(default_factory=list)
    # Компании-исключения (по всему тексту)
    brand_negatives: list[str] = Field(default_factory=list)
    # Ключевые навыки: +5 за каждое совпадение (макс +40)
    stack_keywords: list[str] = Field(default_factory=list)
    # Уровень: регэксп -> баллы бонуса (например "middle|средн": 10)
    level_bonus: dict[str, int] = Field(default_factory=dict)


class TelegramConfig(BaseModel):
    """Автоответы AI-рекрутерам (ГигаРекрутер и т.п.) в Telegram."""

    session_file: str = "tg_session"
    # Подстроки имени/username чатов, на которые реагируем
    recruiter_patterns: list[str] = Field(
        default_factory=lambda: ["гигарекрутер", "gigarecruiter"]
    )
    # false: черновик ответа в «Избранное», отправляешь сам (рекомендуется
    # для начала); true: бот отвечает в чат сам после паузы
    auto_reply: bool = False
    reply_delay_min_sec: float = 45.0
    reply_delay_max_sec: float = 120.0
    # Сколько последних сообщений диалога отдавать Claude как контекст
    history_limit: int = 30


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
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    db_path: str = "hh_autoapply.sqlite3"
    manual_review_csv: str = "manual_review.csv"


class Secrets(BaseSettings):
    """Секреты из .env / переменных окружения."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    hh_access_token: str = ""
    anthropic_api_key: str = ""
    # Telegram API (my.telegram.org -> API development tools)
    tg_api_id: int = 0
    tg_api_hash: str = ""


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
