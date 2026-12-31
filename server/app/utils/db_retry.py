"""Повтор транзакций при PostgreSQL deadlock (40P01) / serialization failure (40001)."""

import functools
import logging
import random
import time
from typing import Callable, TypeVar

from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)

_RETRYABLE_PGCODES = frozenset({"40P01", "40001"})
_T = TypeVar("_T")


def is_deadlock_error(exc: BaseException) -> bool:
    """Проверить, является ли исключение дедлоком или конфликтом сериализации."""
    orig = getattr(exc, "orig", None)
    pgcode = getattr(orig, "pgcode", None)
    if pgcode in _RETRYABLE_PGCODES:
        return True
    msg = str(exc).lower()
    return "deadlock detected" in msg or "could not serialize access" in msg


def retry_on_deadlock(
    max_attempts: int = 3, base_delay: float = 0.05
) -> Callable[[Callable[..., _T]], Callable[..., _T]]:
    """Декоратор для повторного выполнения операции при deadlock БД."""

    def decorator(fn: Callable[..., _T]) -> Callable[..., _T]:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            for attempt in range(1, max_attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except OperationalError as exc:
                    if not is_deadlock_error(exc) or attempt >= max_attempts:
                        raise
                    # Откатываем сессию, если передана аргументом/на self.db
                    db = kwargs.get("db")
                    if db is None and args:
                        db = getattr(args[0], "db", None)
                    if db is not None and hasattr(db, "rollback"):
                        db.rollback()
                    sleep_for = base_delay * (2 ** (attempt - 1)) + random.uniform(
                        0, 0.03
                    )
                    logger.warning(
                        "DB deadlock in %s (attempt %d/%d), retrying in %.3fs",
                        fn.__name__,
                        attempt,
                        max_attempts,
                        sleep_for,
                    )
                    time.sleep(sleep_for)
            raise RuntimeError("Unreachable")

        return wrapper

    return decorator
