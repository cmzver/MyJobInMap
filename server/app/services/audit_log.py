"""
Audit Log Service
=================
Логирование административных действий в структурированный лог и таблицу БД
``audit_events`` для расследования инцидентов и трассировки.
"""

import logging
from typing import Optional

from app.utils.log_redaction import redact
from app.utils.request_context import request_id_var

logger = logging.getLogger("audit")


def _persist_audit_event(
    *,
    action: str,
    user_id: Optional[int],
    username: str,
    detail: str,
    target_type: Optional[str],
    target_id: Optional[int],
    ip_address: Optional[str],
) -> None:
    """Best-effort запись в ``audit_events`` через отдельную короткую сессию."""
    try:
        from app.models.audit import AuditEventModel
        from app.models.base import SessionLocal

        db = SessionLocal()
        try:
            db.add(
                AuditEventModel(
                    action=action[:64],
                    actor_user_id=user_id,
                    actor_username=(username or "")[:100],
                    target_type=target_type[:64] if target_type else None,
                    target_id=target_id,
                    ip_address=ip_address[:64] if ip_address else None,
                    request_id=request_id_var.get(),
                    detail=detail[:4000],
                )
            )
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()
    except Exception:
        # Никогда не роняем бизнес-запрос из-за недоступности таблицы аудита
        pass


def audit_log(
    action: str,
    user_id: Optional[int],
    username: str,
    detail: str = "",
    target_type: Optional[str] = None,
    target_id: Optional[int] = None,
    ip_address: Optional[str] = None,
):
    """Записать административное действие в лог и таблицу ``audit_events``."""
    safe_detail = redact(detail) if detail else ""
    parts = [
        f"ACTION={action}",
        f"user={username}(id={user_id})",
    ]
    if target_type:
        parts.append(f"target={target_type}")
    if target_id is not None:
        parts.append(f"target_id={target_id}")
    if ip_address:
        parts.append(f"ip={ip_address}")
    if safe_detail:
        parts.append(f"detail={safe_detail}")

    logger.info(" | ".join(parts))
    _persist_audit_event(
        action=action,
        user_id=user_id,
        username=username,
        detail=safe_detail,
        target_type=target_type,
        target_id=target_id,
        ip_address=ip_address,
    )


def audit_user_created(
    admin_id: int,
    admin_name: str,
    new_user_id: int,
    new_username: str,
    ip: Optional[str] = None,
):
    audit_log(
        "user_create",
        admin_id,
        admin_name,
        f"Created user '{new_username}'",
        "user",
        new_user_id,
        ip,
    )


def audit_user_updated(
    admin_id: int,
    admin_name: str,
    target_user_id: int,
    changes: str,
    ip: Optional[str] = None,
):
    audit_log("user_update", admin_id, admin_name, changes, "user", target_user_id, ip)


def audit_user_deleted(
    admin_id: int,
    admin_name: str,
    target_user_id: int,
    target_username: str,
    ip: Optional[str] = None,
):
    audit_log(
        "user_delete",
        admin_id,
        admin_name,
        f"Deleted user '{target_username}'",
        "user",
        target_user_id,
        ip,
    )


def audit_backup_created(
    admin_id: int, admin_name: str, filename: str, ip: Optional[str] = None
):
    audit_log(
        "backup_create",
        admin_id,
        admin_name,
        f"Created backup '{filename}'",
        "backup",
        ip_address=ip,
    )


def audit_backup_restored(
    admin_id: int, admin_name: str, filename: str, ip: Optional[str] = None
):
    audit_log(
        "backup_restore",
        admin_id,
        admin_name,
        f"Restored from '{filename}'",
        "backup",
        ip_address=ip,
    )


def audit_backup_deleted(
    admin_id: int, admin_name: str, filename: str, ip: Optional[str] = None
):
    audit_log(
        "backup_delete",
        admin_id,
        admin_name,
        f"Deleted backup '{filename}'",
        "backup",
        ip_address=ip,
    )


def audit_login_success(user_id: int, username: str, ip: Optional[str] = None):
    audit_log("login_success", user_id, username, ip_address=ip)


def audit_login_failed(username: str, ip: Optional[str] = None):
    logger.warning("ACTION=login_failed | user=%s | ip=%s", username, ip or "unknown")
    _persist_audit_event(
        action="login_failed",
        user_id=None,
        username=username,
        detail="",
        target_type="auth",
        target_id=None,
        ip_address=ip,
    )
