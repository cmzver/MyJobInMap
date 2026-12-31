"""Контекст текущего HTTP-запроса (contextvars) для сквозного структурного логирования."""

from contextvars import ContextVar, Token
from typing import Optional

request_id_var: ContextVar[Optional[str]] = ContextVar("fw_request_id", default=None)
user_id_var: ContextVar[Optional[int]] = ContextVar("fw_user_id", default=None)
org_id_var: ContextVar[Optional[int]] = ContextVar("fw_org_id", default=None)


def set_request_id(value: Optional[str]) -> Token:
    return request_id_var.set(value)


def reset_request_id(token: Token) -> None:
    request_id_var.reset(token)


def bind_actor(user_id: Optional[int], org_id: Optional[int]) -> None:
    user_id_var.set(user_id)
    org_id_var.set(org_id)


def clear_actor() -> None:
    user_id_var.set(None)
    org_id_var.set(None)
