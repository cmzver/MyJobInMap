"""
FieldWorker API Server
======================
REST API для управления заявками выездных сотрудников.

Запуск:
    uvicorn main:app --reload --host 0.0.0.0 --port 8001

Или:
    cd server
    python -m uvicorn main:app --reload --host 0.0.0.0 --port 8001
"""

import logging
import os
import sys
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api import api_router
from app.config import settings
from app.models import SessionLocal, engine, get_db
from app.models.base import run_migrations
from app.services import create_default_users, get_current_superadmin, init_firebase
from app.services.backup_scheduler import (
    get_scheduler_status,
    start_scheduler,
    stop_scheduler,
)
from app.services.ip_guard import ip_guard
from app.services.observability import init_sentry
from app.services.periodic_jobs import start_periodic_jobs, stop_periodic_jobs
from app.services.websocket_manager import ws_manager
from app.utils import log_redaction, validation_messages
from app.utils.request_context import (
    clear_actor,
    org_id_var,
    request_id_var,
    reset_request_id,
    set_request_id,
    user_id_var,
)

# ============================================================================
# Lifespan events
# ============================================================================


# Настройка логирования
def setup_logging():
    """Настройка логирования с поддержкой JSON для production."""
    log_format = settings.LOG_FORMAT if hasattr(settings, "LOG_FORMAT") else "text"
    log_level = (
        getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
        if hasattr(settings, "LOG_LEVEL")
        else logging.INFO
    )

    if log_format == "json":
        # JSON формат для production (легко парсить в ELK/Loki)
        import json

        class JsonFormatter(logging.Formatter):
            def format(self, record):
                log_record = {
                    "timestamp": self.formatTime(record, self.datefmt),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
                req_id = request_id_var.get()
                if req_id:
                    log_record["request_id"] = req_id
                uid = user_id_var.get()
                if uid is not None:
                    log_record["user_id"] = uid
                oid = org_id_var.get()
                if oid is not None:
                    log_record["organization_id"] = oid
                if record.exc_info:
                    log_record["exception"] = self.formatException(record.exc_info)
                return json.dumps(log_record, ensure_ascii=False)

        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logging.basicConfig(level=log_level, handlers=[handler])
    else:
        # Текстовый формат для разработки.
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s [%(levelname)s] %(message)s",
            handlers=[logging.StreamHandler()],
        )


setup_logging()
# uvicorn пишет query целиком — /ws?token=<JWT> оказывался в docker logs
log_redaction.install()
init_sentry()
logger = logging.getLogger(__name__)

METRICS_ENABLED = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup и shutdown события"""
    # Startup
    app.state.start_time = datetime.now(
        timezone.utc
    )  # Инициализация времени старта для uptime

    logger.info("🚀 Starting FieldWorker Server...")
    logger.info(f"   📁 Base dir: {settings.BASE_DIR}")
    logger.info("   🗄️ Database configured")

    # Для локальной разработки допустим удобный auto-migrate. В production
    # Docker это выключено: отдельный одноразовый migrate-сервис завершает
    # схему до запуска API/worker и исключает гонки нескольких реплик.
    if settings.RUN_MIGRATIONS_ON_STARTUP:
        run_migrations()

    # Тестовые admin/admin и user/user допустимы только в development.
    if not settings.is_production:
        with SessionLocal() as db:
            create_default_users(db)

    # Инициализация Firebase
    init_firebase()

    # Запуск планировщика бэкапов (если включён)
    start_scheduler()
    # Напоминания о сроках заявок и дайджест просрочки
    start_periodic_jobs()
    from app.services.outbox_service import start_outbox

    if settings.OUTBOX_ENABLED:
        start_outbox()
    # Несколько процессов API: шина WebSocket и лидер фоновых заданий в Redis
    from app.services import redis_realtime
    from app.services.websocket_manager import ws_manager

    if redis_realtime.start_subscriber(ws_manager.handle_bus_message):
        redis_realtime.start_leader_election()
        logger.info("   🔁 Realtime via Redis: %s", redis_realtime.PROCESS_ID)
    from app.services import metrics

    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        removed = metrics.cleanup_dead_processes()
        logger.info("   📊 Metrics: multiprocess mode (убрано упавших: %s)", removed)

    logger.info("✅ Server ready!")
    logger.info(f"   📡 API docs: http://localhost:{settings.PORT}/docs")
    logger.info(f"   🖥️  Admin: http://localhost:{settings.PORT}/admin")

    yield  # Приложение работает

    # Shutdown
    logger.info("🛑 Shutting down server...")
    from app.services.outbox_service import stop_outbox

    await stop_outbox()
    from app.services import redis_realtime

    await redis_realtime.stop()
    metrics.mark_this_process_dead()
    await stop_periodic_jobs()
    stop_scheduler()
    engine.dispose()

    # Ждём завершения фоновых потоков
    # (кроме текущего: lifespan может идти не в главном потоке — TestClient)
    current = threading.current_thread()
    for thread in threading.enumerate():
        if (
            thread.daemon
            and thread.is_alive()
            and thread is not current
            and thread.name != "MainThread"
        ):
            thread.join(timeout=2.0)

    logger.info("👋 Server stopped")


# ============================================================================
# FastAPI App
# ============================================================================

_docs_enabled = (
    settings.DOCS_ENABLED
    if settings.DOCS_ENABLED is not None
    else not settings.is_production
)

app = FastAPI(
    title=settings.API_TITLE,
    description=settings.API_DESCRIPTION,
    version=settings.API_VERSION,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
    lifespan=lifespan,
)

# CORS — настраивается через переменную окружения CORS_ORIGINS
# По умолчанию разрешены все origins для разработки
_cors_origins = settings.CORS_ORIGINS
if "*" in _cors_origins and settings.is_production:
    logger.warning(
        "⚠️  CORS allow_origins=['*'] в production! "
        "Задайте CORS_ORIGINS в .env (через запятую)"
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=len(_cors_origins) > 0 and "*" not in _cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================================
# Request ID Middleware — уникальный ID для каждого запроса
# ============================================================================


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Добавляет уникальный X-Request-ID к каждому запросу для трассировки и JSON-логов."""

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        request.state.request_id = request_id
        token = set_request_id(request_id)
        try:
            response = await call_next(request)
        finally:
            clear_actor()
            reset_request_id(token)
        response.headers["X-Request-ID"] = request_id
        # Defense-in-depth заголовки безопасности даже при работе без Caddy
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        return response


app.add_middleware(RequestIDMiddleware)


# ============================================================================
# IP Guard Middleware — бан по IP + защита от перебора/DDoS
# ============================================================================

# Эти пути не проходят через guard, чтобы healthcheck Docker и preflight CORS
# не могли случайно упереться в лимит и «уронить» контейнер.
_GUARD_EXEMPT_PATHS = {"/health", "/health/live", "/health/ready", "/api/health"}


class IPGuardMiddleware(BaseHTTPMiddleware):
    """Отклоняет запросы с забаненных IP и авто-банит при всплеске запросов.

    Решение принимает сервис ip_guard (бан-лист кэшируется в памяти, БД
    дёргается не чаще раза в CACHE_TTL). Синхронная работа с БД вынесена в
    threadpool, чтобы не блокировать event loop.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS" or request.url.path in _GUARD_EXEMPT_PATHS:
            return await call_next(request)

        ip = ip_guard.get_client_ip(request)

        def _evaluate():
            db = SessionLocal()
            try:
                return ip_guard.evaluate(db, ip)
            finally:
                db.close()

        try:
            decision = await run_in_threadpool(_evaluate)
        except Exception:
            logger.exception("IP guard evaluation failed; allowing request")
            decision = None

        if decision:
            headers = {}
            retry_after = decision.get("retry_after")
            if retry_after:
                headers["Retry-After"] = str(retry_after)
            if decision.get("reason") == "ddos":
                message = "Слишком много запросов. Доступ временно ограничен."
            else:
                message = "Доступ заблокирован. Обратитесь к администратору."
            return JSONResponse(
                status_code=decision["status"],
                content={"detail": message},
                headers=headers,
            )

        return await call_next(request)


app.add_middleware(IPGuardMiddleware)


# ============================================================================
# Prometheus Metrics — /metrics endpoint
# ============================================================================

try:
    from prometheus_fastapi_instrumentator import Instrumentator

    instrumentator = Instrumentator(
        should_group_status_codes=True,
        should_ignore_untemplated=True,
        should_respect_env_var=False,
        excluded_handlers=["/metrics", "/health", "/health/detailed"],
        env_var_name="ENABLE_METRICS",
    )
    instrumentator.instrument(app).expose(
        app, endpoint="/metrics", include_in_schema=False
    )
    METRICS_ENABLED = True
    logger.info("📊 Prometheus metrics enabled at /metrics")
except ImportError:
    METRICS_ENABLED = False


# ============================================================================
# Global Exception Handlers
# ============================================================================


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Унифицированный формат ошибок валидации Pydantic.

    ``error`` — готовая для показа строка («Поле «title»: обязательное
    поле»): клиенты выводят её как есть.
    """
    errors = validation_messages.humanize(exc.errors())

    request_id = getattr(request.state, "request_id", None)
    logger.warning(
        "Validation error [%s]: %s %s — %d error(s)",
        request_id,
        request.method,
        request.url.path,
        len(errors),
    )
    return JSONResponse(
        status_code=422,
        content={
            "error": validation_messages.summary(errors),
            "details": errors,
            "request_id": request_id,
        },
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Централизованный обработчик непойманных исключений — JSON вместо stack trace."""
    request_id = getattr(request.state, "request_id", None)
    logger.error(
        "Unhandled exception [%s]: %s %s — %s: %s",
        request_id,
        request.method,
        request.url.path,
        type(exc).__name__,
        str(exc),
        exc_info=True,
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "Внутренняя ошибка сервера",
            "request_id": request_id,
        },
    )


from sqlalchemy.exc import DataError
from sqlalchemy.orm.exc import StaleDataError

# SQLSTATE PostgreSQL → понятная причина. 22003 — число вне диапазона столбца
# (например, id из пути больше int4), 22001 — строка длиннее столбца.
_DATA_ERROR_MESSAGES = {
    "22003": "Число вне допустимого диапазона",
    "22001": "Слишком длинное значение",
    "22007": "Неверный формат даты или времени",
    "22008": "Дата или время вне допустимого диапазона",
    "22P02": "Неверный формат значения",
}


@app.exception_handler(DataError)
async def data_error_handler(request: Request, exc: DataError):
    """Значение, которое БД не может принять (вне диапазона, слишком длинное),
    — ошибка запроса (422), а не сбой сервера (500)."""
    code = getattr(exc.orig, "pgcode", None) or getattr(exc.orig, "sqlstate", None)
    request_id = getattr(request.state, "request_id", None)
    logger.warning(
        "Data error [%s]: %s %s — SQLSTATE %s",
        request_id,
        request.method,
        request.url.path,
        code,
    )
    return JSONResponse(
        status_code=422,
        content={
            "detail": _DATA_ERROR_MESSAGES.get(code, "Недопустимое значение в запросе"),
            "request_id": request_id,
        },
    )


@app.exception_handler(StaleDataError)
async def concurrent_task_update_handler(request: Request, exc: StaleDataError):
    return JSONResponse(
        status_code=409,
        content={
            "detail": {
                "code": "task_conflict",
                "message": "Заявка изменена другим запросом. Обновите её и сравните изменения.",
            }
        },
    )


# Portal SPA - НЕ используем StaticFiles, т.к. он не поддерживает SPA fallback
# Вместо этого используем кастомный route /portal/{path} ниже
logger.info(f"   🆕 Portal: http://localhost:{settings.PORT}/portal")

# API роутеры
app.include_router(api_router)


# ============================================================================
# Web Routes - Redirect to Portal
# ============================================================================


@app.get("/", include_in_schema=False)
async def root():
    """Редирект на портал"""
    return RedirectResponse(url="/portal/")


@app.get("/admin", include_in_schema=False)
async def admin_redirect():
    """Редирект /admin → /portal/"""
    return RedirectResponse(url="/portal/")


@app.get("/admin/", include_in_schema=False)
async def admin_page_redirect():
    """Редирект /admin/ → /portal/"""
    return RedirectResponse(url="/portal/")


@app.get("/admin/login", include_in_schema=False)
async def admin_login_redirect():
    """Редирект на портал (авторизация в SPA)"""
    return RedirectResponse(url="/portal/login")


@app.get("/workspace", include_in_schema=False)
async def workspace_redirect():
    """Редирект /workspace → /portal/"""
    return RedirectResponse(url="/portal/")


@app.get("/workspace/", include_in_schema=False)
async def workspace_page_redirect():
    """Редирект /workspace/ → /portal/"""
    return RedirectResponse(url="/portal/")


# ============================================================================
# SPA Fallback - для client-side routing
# ============================================================================


@app.get("/portal/", include_in_schema=False)
async def portal_index():
    """Главная страница портала"""
    portal_dist = settings.BASE_DIR.parent / "portal" / "dist"
    index_path = portal_dist / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"error": "Portal not found"}


@app.get("/portal/{full_path:path}", include_in_schema=False)
async def portal_spa_fallback(full_path: str):
    """
    SPA fallback: возвращает index.html для всех маршрутов портала.
    Это позволяет React Router работать при обновлении страницы.
    """
    portal_dist = (settings.BASE_DIR.parent / "portal" / "dist").resolve()

    # Если запрашивается реальный файл (assets, images) - вернуть его
    file_path = (portal_dist / full_path).resolve()
    try:
        file_path.relative_to(portal_dist)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
    if file_path.exists() and file_path.is_file():
        return FileResponse(file_path)

    # Иначе возвращаем index.html для SPA routing
    index_path = portal_dist / "index.html"
    if index_path.exists():
        return FileResponse(index_path)

    return {"error": "Portal not found"}


# ============================================================================
# Health Check
# ============================================================================


@app.get("/health/live", tags=["System"])
def health_live():
    """Быстрая liveness-проба без обращений к БД."""
    return {"status": "ok", "version": settings.API_VERSION}


@app.get("/health/ready", tags=["System"])
def health_ready(db: Session = Depends(get_db)):
    """Readiness-проба: проверяет БД (и Redis при включённой realtime-шине)."""
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Readiness check database probe failed")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unavailable",
                "version": settings.API_VERSION,
                "database": "error",
            },
        )

    redis_status = "disabled"
    if settings.REALTIME_REDIS_ENABLED or settings.TASK_QUEUE_ENABLED:
        try:
            import redis as redis_lib

            r = redis_lib.from_url(
                settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2
            )
            r.ping()
            redis_status = "connected"
        except Exception:
            logger.exception("Readiness check Redis probe failed")
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "unavailable",
                    "version": settings.API_VERSION,
                    "database": "connected",
                    "redis": "error",
                },
            )

    return {
        "status": "ok",
        "version": settings.API_VERSION,
        "database": "connected",
        "redis": redis_status,
    }


@app.get("/health", tags=["System"])
def health_check(db: Session = Depends(get_db)):
    """Проверка состояния сервера с реальной проверкой БД"""
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Health check database probe failed")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unavailable",
                "version": settings.API_VERSION,
                "database": "error",
            },
        )

    return {
        "status": "ok",
        "version": settings.API_VERSION,
        "database": "connected",
    }


@app.get("/health/detailed", tags=["System"])
def health_check_detailed(
    db: Session = Depends(get_db),
    admin=Depends(get_current_superadmin),
):
    """
    Детальная проверка состояния сервера (только для суперадмина).
    """
    import platform

    import psutil

    from app.models import TaskModel, UserModel
    from app.services.geocoding import geocoding_service
    from app.services.push import firebase_app

    # Database check
    db_status = "ok"
    task_count = 0
    user_count = 0
    try:
        task_count = db.query(TaskModel).count()
        user_count = db.query(UserModel).count()
    except Exception:
        logger.exception("Detailed health check DB probe failed")
        db_status = "error"

    # Memory info
    process = psutil.Process()
    memory_info = process.memory_info()

    return {
        "status": "ok" if db_status == "ok" else "degraded",
        "version": settings.API_VERSION,
        "python_version": platform.python_version(),
        "database": {
            "status": db_status,
            "tasks_count": task_count,
            "users_count": user_count,
        },
        "firebase": {
            "enabled": firebase_app is not None,
        },
        "geocoding": {
            "cache_size": geocoding_service.cache_size,
            "cache_max_size": geocoding_service._cache_max_size,
        },
        "backup_scheduler": get_scheduler_status(),
        "websocket": ws_manager.get_status(),
        "memory": {
            "rss_mb": round(memory_info.rss / 1024 / 1024, 2),
            "vms_mb": round(memory_info.vms / 1024 / 1024, 2),
        },
        "system": {
            "platform": platform.system(),
            "cpu_count": psutil.cpu_count(),
        },
    }


@app.get("/api/info", tags=["System"])
def server_info(
    db: Session = Depends(get_db),
    admin=Depends(get_current_superadmin),
):
    """Информация о сервере"""
    from app.models import TaskModel, TaskPhotoModel, UserModel
    from app.services.geocoding import geocoding_service
    from app.services.push import firebase_app

    # Время работы сервера
    start_time = getattr(app.state, "start_time", datetime.now(timezone.utc))
    uptime_seconds = max(
        0, int((datetime.now(timezone.utc) - start_time).total_seconds())
    )
    hours = uptime_seconds // 3600
    minutes = (uptime_seconds % 3600) // 60
    uptime = f"{hours}ч {minutes}м" if hours > 0 else f"{minutes}м"

    # Размер БД — извлекаем путь из настроек
    db_url = settings.DATABASE_URL
    if db_url.startswith("sqlite"):
        db_path = db_url.split("///")[-1] if "///" in db_url else "tasks.db"
    else:
        db_path = None
    if db_path and os.path.exists(db_path):
        db_size_bytes = os.path.getsize(db_path)
        if db_size_bytes > 1024 * 1024:
            database_size = f"{db_size_bytes / (1024 * 1024):.1f} МБ"
        else:
            database_size = f"{db_size_bytes / 1024:.1f} КБ"
    else:
        database_size = "N/A"

    # Статистика
    tasks_count = db.query(TaskModel).count()
    users_count = db.query(UserModel).count()
    photos_count = db.query(TaskPhotoModel).count()

    return {
        "version": settings.API_VERSION,
        "uptime": uptime,
        "database_size": database_size,
        "tasks_count": tasks_count,
        "users_count": users_count,
        "photos_count": photos_count,
        "firebase_enabled": firebase_app is not None,
        "geocoding_cache_size": geocoding_service.cache_size,
    }


# ============================================================================
# Entry Point
# ============================================================================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=settings.PORT,
        reload=False,
        access_log=False,
        log_level="info",
    )
