"""SQLAlchemy-модели и операции с локальной базой учёта откликов."""
from __future__ import annotations

import enum
from datetime import date, datetime, time

from sqlalchemy import String, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class ApplyStatus(enum.StrEnum):
    APPLIED = "applied"
    SKIPPED = "skipped"
    MANUAL = "manual"
    ERROR = "error"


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
    created_at: Mapped[datetime] = mapped_column(default=datetime.now, index=True)


SessionFactory = sessionmaker[Session]


def create_session_factory(db_path: str) -> SessionFactory:
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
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


def known_vacancy_ids(session_factory: SessionFactory) -> set[str]:
    with session_factory() as session:
        rows = session.scalars(select(Application.vacancy_id).distinct()).all()
    return set(rows)


def record_application(
    session_factory: SessionFactory,
    vacancy: dict,
    status: ApplyStatus,
    reason: str = "",
) -> None:
    vacancy_id = str(vacancy.get("id", ""))
    name = vacancy.get("name") or ""
    employer = (vacancy.get("employer") or {}).get("name") or ""
    url = vacancy.get("alternate_url") or ""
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
            )
        )
