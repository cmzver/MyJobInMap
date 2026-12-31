"""Лёгкий потокобезопасный Circuit Breaker (предохранитель) для внешних сервисов.

Состояния:
- ``closed`` — запросы пропускаются; после ``failure_threshold`` подряд идущих
  сбоев предохранитель размыкается (``open``);
- ``open`` — запросы мгновенно отклоняются без ожидания таймаута в течение
  ``recovery_timeout`` секунд;
- ``half_open`` — по истечении паузы пропускается пробный запрос: успех закрывает
  предохранитель, ошибка снова размыкает его.
"""

import logging
import threading
import time
from typing import Dict

logger = logging.getLogger(__name__)


class CircuitBreakerOpenError(RuntimeError):
    """Внешний сервис временно изолирован предохранителем."""

    def __init__(self, name: str, retry_after: float):
        self.name = name
        self.retry_after = max(0.0, retry_after)
        super().__init__(
            f"Сервис '{name}' временно недоступен (повтор через {self.retry_after:.0f} с)"
        )


class CircuitBreaker:
    """Потокобезопасный предохранитель для одного внешнего узла/сервиса."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        recovery_timeout: float = 60.0,
    ) -> None:
        self.name = name
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_timeout = max(1.0, recovery_timeout)
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if time.monotonic() - self._opened_at >= self.recovery_timeout:
                return "half_open"
            return "open"

    def allow_request(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            elapsed = time.monotonic() - self._opened_at
            if elapsed >= self.recovery_timeout:
                return True
            return False

    def check(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            remaining = self.recovery_timeout - (time.monotonic() - self._opened_at)
            if remaining > 0:
                raise CircuitBreakerOpenError(self.name, remaining)

    def record_success(self) -> None:
        with self._lock:
            if self._opened_at is not None or self._failures > 0:
                logger.info("CircuitBreaker[%s]: closed (recovered)", self.name)
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                if self._opened_at is None:
                    logger.warning(
                        "CircuitBreaker[%s]: OPEN after %d failures (cooldown %.0fs)",
                        self.name,
                        self._failures,
                        self.recovery_timeout,
                    )
                self._opened_at = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None


_REGISTRY_LOCK = threading.Lock()
_REGISTRY: Dict[str, CircuitBreaker] = {}
_MAX_REGISTRY_SIZE = 200


def get_circuit_breaker(
    name: str, *, failure_threshold: int = 5, recovery_timeout: float = 60.0
) -> CircuitBreaker:
    with _REGISTRY_LOCK:
        cb = _REGISTRY.get(name)
        if cb is None:
            if len(_REGISTRY) >= _MAX_REGISTRY_SIZE:
                # Вытесняем самый старый ключ, чтобы реестр не рос бесконечно
                oldest = next(iter(_REGISTRY))
                del _REGISTRY[oldest]
            cb = CircuitBreaker(
                name,
                failure_threshold=failure_threshold,
                recovery_timeout=recovery_timeout,
            )
            _REGISTRY[name] = cb
        return cb


def reset_all_circuit_breakers() -> None:
    with _REGISTRY_LOCK:
        for cb in _REGISTRY.values():
            cb.reset()
