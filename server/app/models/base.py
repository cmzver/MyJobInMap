"""
Database Base
==============
Базовая конфигурация SQLAlchemy.
"""

import logging
import time
from datetime import datetime, timezone

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)

from app.config import settings


def utcnow() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def get_database_url() -> str:
    """Получить URL базы данных"""
    url = settings.DATABASE_URL
    # Heroku-style postgres:// -> postgresql://
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return url


def _register_unicode_case_functions(dbapi_connection, _connection_record):
    """Перегрузить lower/upper в SQLite для корректной свёртки Unicode.

    Встроенные lower/upper в SQLite не работают с не-ASCII (напр. кириллицей),
    из-за чего ILIKE по русскому тексту находит подстроки только в той же
    раскладке. На PostgreSQL это не нужно — там lower/upper Unicode-aware.
    """
    dbapi_connection.create_function(
        "lower", 1, lambda v: v.lower() if isinstance(v, str) else v
    )
    dbapi_connection.create_function(
        "upper", 1, lambda v: v.upper() if isinstance(v, str) else v
    )
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def _attach_slow_query_profiler(eng) -> None:
    """Логировать SQL-запросы медленнее settings.SLOW_QUERY_THRESHOLD_MS."""

    @event.listens_for(eng, "before_cursor_execute")
    def _before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        conn.info.setdefault("_query_start_times", []).append(time.perf_counter())

    @event.listens_for(eng, "after_cursor_execute")
    def _after_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        stack = conn.info.get("_query_start_times")
        if not stack:
            return
        elapsed_ms = (time.perf_counter() - stack.pop()) * 1000.0
        threshold = settings.SLOW_QUERY_THRESHOLD_MS
        if threshold > 0 and elapsed_ms >= threshold:
            compact = " ".join(statement.split())[:300]
            logger.warning("Slow SQL (%.1f ms): %s", elapsed_ms, compact)


def create_db_engine(url: str):
    """Построить engine под диалект URL — единая точка переключения режима БД.

    * **SQLite in-memory** — общий pool (StaticPool), чтобы сессии видели одну БД.
    * **SQLite file** — стандартный QueuePool с независимыми транзакциями.
    * **PostgreSQL** — пул соединений с pre-ping и ротацией (несколько
      процессов: web + worker).
    * прочее — engine с настройками по умолчанию.
    """
    if url.startswith("sqlite"):
        parsed_url = make_url(url)
        is_memory = parsed_url.database in (None, "", ":memory:") or (
            parsed_url.query.get("mode") == "memory"
        )
        engine_options = {
            "connect_args": {"check_same_thread": False},
            "echo": False,
        }
        if is_memory:
            engine_options["poolclass"] = StaticPool
        eng = create_engine(url, **engine_options)
        event.listen(eng, "connect", _register_unicode_case_functions)
        return eng
    if url.startswith("postgresql") or url.startswith("postgres"):
        pg_opts: list[str] = []
        if settings.PG_STATEMENT_TIMEOUT_MS > 0:
            pg_opts.append(f"-c statement_timeout={settings.PG_STATEMENT_TIMEOUT_MS}")
        if settings.PG_LOCK_TIMEOUT_MS > 0:
            pg_opts.append(f"-c lock_timeout={settings.PG_LOCK_TIMEOUT_MS}")
        connect_args = {"options": " ".join(pg_opts)} if pg_opts else {}
        eng = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
            pool_recycle=300,
            pool_timeout=30,
            connect_args=connect_args,
            echo=False,
        )
        _attach_slow_query_profiler(eng)
        return eng
    return create_engine(url, echo=False)


SQLALCHEMY_DATABASE_URL = get_database_url()
engine = create_db_engine(SQLALCHEMY_DATABASE_URL)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """SQLAlchemy 2.0 declarative base class."""

    pass


logger.info(
    "DB: %s",
    (
        "PostgreSQL"
        if settings.is_postgres
        else "SQLite" if settings.is_sqlite else "Unknown"
    ),
)
logger.info(
    "URL: %s",
    make_url(SQLALCHEMY_DATABASE_URL).render_as_string(hide_password=True),
)


def get_db():
    """Dependency для получения сессии БД"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """Создание таблиц"""
    Base.metadata.create_all(bind=engine)


def run_migrations():
    """Запуск Alembic миграций (upgrade head).

    Безопасно для production: если alembic_version таблица уже
    на актуальной ревизии — ничего не делает.
    Если БД до-alembic — определяет стартовую точку по наличию таблиц
    и применяет только недостающие миграции.
    """
    from pathlib import Path

    from sqlalchemy import inspect as sa_inspect

    alembic_dir = Path(__file__).resolve().parent.parent.parent / "alembic"
    alembic_ini = Path(__file__).resolve().parent.parent.parent / "alembic.ini"

    if not alembic_dir.exists() or not alembic_ini.exists():
        logger.warning("Alembic not configured, skipping migrations")
        return

    try:
        from alembic import command
        from alembic.config import Config
        from alembic.runtime.migration import MigrationContext

        alembic_cfg = Config(str(alembic_ini))
        alembic_cfg.set_main_option("script_location", str(alembic_dir))
        # Не даём Alembic перезаписывать logging приложения при старте сервера.
        alembic_cfg.attributes["configure_logger"] = False

        # Проверяем текущую ревизию
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            current_rev = ctx.get_current_revision()

        if current_rev is None:
            # Нет alembic_version — определяем стартовую точку
            inspector = sa_inspect(engine)
            existing_tables = set(inspector.get_table_names())

            if not existing_tables or existing_tables == {"alembic_version"}:
                # Ранние миграции рассчитаны на существовавшую до Alembic схему.
                # Для пустой БД сначала создаём актуальную metadata, затем stamp.
                logger.info("🔄 New database, creating current schema...")
                Base.metadata.create_all(bind=engine)
                command.stamp(alembic_cfg, "head")
            else:
                # До-alembic БД — определяем до какой миграции дошли
                # Порядок: organizations → chat tables → avatar_path
                if "users" in existing_tables:
                    columns = {c["name"] for c in inspector.get_columns("users")}
                    if "avatar_path" in columns:
                        # Наличие avatar_path доказывает только эту ревизию, а не
                        # актуальный head. Остальные миграции нужно выполнить.
                        logger.info(
                            "🔄 Avatar schema detected, applying remaining migrations..."
                        )
                        command.stamp(alembic_cfg, "20260319_0001")
                        command.upgrade(alembic_cfg, "head")
                    elif "conversations" in existing_tables:
                        # Чат есть, аватарки нет → stamp chat migration, upgrade далее
                        logger.info(
                            "🔄 Chat tables exist, applying remaining migrations..."
                        )
                        command.stamp(alembic_cfg, "20260317_0001")
                        command.upgrade(alembic_cfg, "head")
                    elif "organizations" in existing_tables:
                        # Организации есть, чата нет → stamp org migration, upgrade далее
                        logger.info(
                            "🔄 Org tables exist, applying remaining migrations..."
                        )
                        command.stamp(alembic_cfg, "20260217_0001")
                        command.upgrade(alembic_cfg, "head")
                    else:
                        # Базовая БД без расширений → stamp base, upgrade всё
                        logger.info("🔄 Base DB detected, applying all migrations...")
                        command.stamp(alembic_cfg, "002")
                        command.upgrade(alembic_cfg, "head")
                else:
                    raise RuntimeError(
                        "Unknown pre-Alembic database schema; refusing to stamp head"
                    )
        else:
            # Применяем pending миграции
            logger.info(f"🔄 Running migrations (current: {current_rev})...")
            command.upgrade(alembic_cfg, "head")

        # Проверяем результат
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            new_rev = ctx.get_current_revision()

        if current_rev != new_rev:
            logger.info(f"✅ Migrations applied: {current_rev} → {new_rev}")
        else:
            logger.info(f"✅ Database up to date (revision: {new_rev})")
    except Exception:
        logger.exception("Migration failed; refusing to start with an unknown schema")
        raise
