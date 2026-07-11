"""SQLAlchemy-модели и операции с локальной базой учёта откликов."""
from __future__ import annotations

import enum
from datetime import date, datetime, time

from sqlalchemy import Engine, String, Text, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class ApplyStatus(enum.StrEnum):
    APPLIED = "applied"
    SKIPPED = "skipped"
    MANUAL = "manual"
    ERROR = "error"


# Вакансии с этими статусами больше не рассматриваются; skipped и error
# пересматриваются на каждом запуске (блэклист мог поменяться, ошибка — пройти)
BLOCKING_STATUSES = (ApplyStatus.APPLIED.value, ApplyStatus.MANUAL.value)


class Base(DeclarativeBase):
    pass


class Vacancy(Base):
    """Кэш просмотренных вакансий."""

    __tablename__ = "vacancies"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(512), default="")
    employer: Mapped[str] = mapped_column(String(512), default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
    first_seen_at: Mapped[datetime] = mapped_column(default=datetime.now)


class Application(Base):
    """Журнал попыток отклика: applied / skipped / manual / error."""

    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    vacancy_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(512), default="")
    employer: Mapped[str] = mapped_column(String(512), default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
    status: Mapped[str] = mapped_column(String(16), index=True)
    reason: Mapped[str] = mapped_column(String(512), default="")
    # Отправленное сопроводительное (и ответы на вопросы) — для аудита
    message: Mapped[str] = mapped_column(Text, default="")
    # Статус переговоров из GET /negotiations: response / invitation / discard
    negotiation_state: Mapped[str] = mapped_column(String(32), default="")
    state_updated_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # Rule-based скор релевантности 0–100 (-1 = не считался)
    score: Mapped[int] = mapped_column(default=-1)
    created_at: Mapped[datetime] = mapped_column(default=datetime.now, index=True)


SessionFactory = sessionmaker[Session]

# Колонки, добавленные после первой версии схемы: досоздаём в существующих БД
_APPLICATIONS_EXTRA_COLUMNS: dict[str, str] = {
    "message": "TEXT DEFAULT ''",
    "negotiation_state": "VARCHAR(32) DEFAULT ''",
    "state_updated_at": "DATETIME",
    "score": "INTEGER DEFAULT -1",
}


def _migrate(engine: Engine) -> None:
    with engine.begin() as conn:
        existing = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(applications)")
        }
        for column, ddl in _APPLICATIONS_EXTRA_COLUMNS.items():
            if column not in existing:
                conn.exec_driver_sql(
                    f"ALTER TABLE applications ADD COLUMN {column} {ddl}"
                )


def create_session_factory(db_path: str) -> SessionFactory:
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    _migrate(engine)
    return sessionmaker(engine, expire_on_commit=False)


def has_any_applications(session_factory: SessionFactory) -> bool:
    with session_factory() as session:
        return session.scalar(select(Application.id).limit(1)) is not None


def applied_count_today(session_factory: SessionFactory) -> int:
    day_start = datetime.combine(date.today(), time.min)
    with session_factory() as session:
        count = session.scalar(
            select(func.count())
            .select_from(Application)
            .where(Application.status == ApplyStatus.APPLIED.value)
            .where(Application.created_at >= day_start)
        )
    return int(count or 0)


def blocked_vacancy_ids(session_factory: SessionFactory) -> set[str]:
    """ID вакансий, к которым не возвращаемся (applied и manual)."""
    with session_factory() as session:
        rows = session.scalars(
            select(Application.vacancy_id)
            .where(Application.status.in_(BLOCKING_STATUSES))
            .distinct()
        ).all()
    return set(rows)


def _vacancy_fields(vacancy: dict) -> tuple[str, str, str, str]:
    return (
        str(vacancy.get("id", "")),
        vacancy.get("name") or "",
        (vacancy.get("employer") or {}).get("name") or "",
        vacancy.get("alternate_url") or "",
    )


def record_application(
    session_factory: SessionFactory,
    vacancy: dict,
    status: ApplyStatus,
    reason: str = "",
    message: str = "",
    score: int = -1,
) -> None:
    vacancy_id, name, employer, url = _vacancy_fields(vacancy)
    with session_factory() as session, session.begin():
        session.merge(Vacancy(id=vacancy_id, name=name, employer=employer, url=url))
        session.add(
            Application(
                vacancy_id=vacancy_id,
                name=name,
                employer=employer,
                url=url,
                status=status.value,
                reason=reason,
                message=message,
                score=score,
            )
        )


def record_skip(session_factory: SessionFactory, vacancy: dict, reason: str) -> None:
    """Скип с upsert: одна строка на вакансию, причина обновляется.

    Скипы пересматриваются на каждом запуске, поэтому без upsert журнал
    раздувался бы дубликатами.
    """
    vacancy_id, name, employer, url = _vacancy_fields(vacancy)
    with session_factory() as session, session.begin():
        session.merge(Vacancy(id=vacancy_id, name=name, employer=employer, url=url))
        existing = session.scalars(
            select(Application)
            .where(Application.vacancy_id == vacancy_id)
            .where(Application.status == ApplyStatus.SKIPPED.value)
        ).first()
        if existing is not None:
            existing.reason = reason
            existing.created_at = datetime.now()
        else:
            session.add(
                Application(
                    vacancy_id=vacancy_id,
                    name=name,
                    employer=employer,
                    url=url,
                    status=ApplyStatus.SKIPPED.value,
                    reason=reason,
                )
            )


def update_negotiation_states(
    session_factory: SessionFactory,
    states: dict[str, tuple[str, datetime | None]],
) -> int:
    """Обновляет статусы переговоров у отправленных откликов. Возвращает число изменений."""
    if not states:
        return 0
    changed = 0
    with session_factory() as session, session.begin():
        rows = session.scalars(
            select(Application)
            .where(Application.status == ApplyStatus.APPLIED.value)
            .where(Application.vacancy_id.in_(states))
        ).all()
        for row in rows:
            state, updated_at = states[row.vacancy_id]
            if row.negotiation_state != state:
                row.negotiation_state = state
                row.state_updated_at = updated_at
                changed += 1
    return changed
