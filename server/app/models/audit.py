"""Персистентный журнал административных и критических действий (audit_events)."""

from sqlalchemy import Column, DateTime, Index, Integer, String, Text

from app.models.base import Base, utcnow


class AuditEventModel(Base):
    """Запись в постоянном журнале аудита."""

    __tablename__ = "audit_events"

    id = Column(Integer, primary_key=True, index=True)
    action = Column(String(64), nullable=False, index=True)
    actor_user_id = Column(Integer, nullable=True, index=True)
    actor_username = Column(String(100), nullable=False, default="")
    target_type = Column(String(64), nullable=True)
    target_id = Column(Integer, nullable=True)
    ip_address = Column(String(64), nullable=True)
    request_id = Column(String(64), nullable=True, index=True)
    detail = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=utcnow, index=True)

    __table_args__ = (Index("ix_audit_events_action_created", "action", "created_at"),)
