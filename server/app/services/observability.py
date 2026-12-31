"""Опциональная интеграция с Sentry / GlitchTip для отслеживания ошибок."""

import logging

from app.config import settings

logger = logging.getLogger(__name__)


def init_sentry() -> bool:
    """Инициализировать Sentry SDK, если задан SENTRY_DSN и пакет установлен."""
    dsn = (settings.SENTRY_DSN or "").strip()
    if not dsn:
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
    except ImportError:
        logger.warning(
            "SENTRY_DSN задан, но пакет sentry-sdk не установлен — трекинг ошибок отключён"
        )
        return False

    sentry_sdk.init(
        dsn=dsn,
        environment=settings.ENVIRONMENT,
        release=f"fieldworker-api@{settings.API_VERSION}",
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        send_default_pii=False,
        integrations=[FastApiIntegration(), SqlalchemyIntegration()],
    )
    logger.info("Sentry error tracking initialized (env=%s)", settings.ENVIRONMENT)
    return True
