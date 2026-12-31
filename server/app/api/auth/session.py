"""
Auth API — session
==================
Выдача, ротация и отзыв токенов: вход (с rate-limit и IP-guard), refresh
(JSON body для мобильных/API клиентов или HttpOnly cookie + double-submit CSRF
для веб-портала) и logout.
"""

import hmac
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.config import settings
from app.models import UserModel, get_db
from app.schemas import RefreshRequest, Token
from app.services import (
    authenticate_user,
    create_access_token,
    issue_refresh_token,
    rotate_refresh_token,
    verify_refresh_token,
)
from app.services.audit_log import audit_login_failed, audit_login_success
from app.services.auth import revoke_refresh_session_by_token
from app.services.ip_guard import ip_guard
from app.services.rate_limiter import login_rate_limiter
from app.services.role_utils import public_role_value
from app.services.user_group_service import resolve_base_access, resolve_role_label
from app.utils import build_user_avatar_url

router = APIRouter(prefix="/api/auth", tags=["Auth"])


def _cookie_secure() -> bool:
    if settings.COOKIE_SECURE is not None:
        return settings.COOKIE_SECURE
    return settings.is_production


def _set_auth_cookies(response: Response, refresh_token: str) -> None:
    """Установить HttpOnly refresh cookie и double-submit CSRF cookie для портала."""
    max_age = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    secure = _cookie_secure()
    samesite = settings.COOKIE_SAMESITE.lower()
    if samesite not in {"lax", "strict", "none"}:
        samesite = "lax"

    response.set_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite=samesite,
        path="/api/auth",
    )
    response.set_cookie(
        key=settings.CSRF_COOKIE_NAME,
        value=secrets.token_urlsafe(32),
        max_age=max_age,
        httponly=False,
        secure=secure,
        samesite=samesite,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    secure = _cookie_secure()
    samesite = settings.COOKIE_SAMESITE.lower()
    if samesite not in {"lax", "strict", "none"}:
        samesite = "lax"
    response.delete_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        path="/api/auth",
        secure=secure,
        samesite=samesite,
    )
    response.delete_cookie(
        key=settings.CSRF_COOKIE_NAME,
        path="/",
        secure=secure,
        samesite=samesite,
    )


def _verify_csrf_double_submit(request: Request) -> None:
    cookie_token = request.cookies.get(settings.CSRF_COOKIE_NAME, "")
    header_token = request.headers.get("X-CSRF-Token", "")
    if (
        not cookie_token
        or not header_token
        or not hmac.compare_digest(cookie_token, header_token)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Некорректный CSRF-токен",
        )


def _build_token_response(
    user: UserModel, db: Session, *, refresh_token: str | None = None
) -> Token:
    """Собрать пару токенов и публичный профиль пользователя."""
    token_data = {
        "sub": user.username,
        "user_id": user.id,
        "role": user.role,
        "auth_version": user.auth_version,
    }
    org_id = user.organization_id
    org_name = user.organization.name if org_id and user.organization else None
    return Token(
        access_token=create_access_token(data=token_data),
        refresh_token=refresh_token or issue_refresh_token(db, user),
        token_type="bearer",
        user_id=user.id,
        username=user.username,
        role=public_role_value(user.role, user.organization_id),
        role_label=resolve_role_label(db, user.role, user.organization_id),
        base_access=resolve_base_access(db, user.role, user.organization_id),
        full_name=user.full_name or user.username,
        avatar_url=build_user_avatar_url(user),
        organization_id=org_id,
        organization_name=org_name,
    )


@router.post("/login", response_model=Token)
def login(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """
    Авторизация пользователя.

    **Rate Limiting**: Максимум 5 попыток входа в течение 60 секунд с одного IP адреса.
    Устанавливает HttpOnly refresh-cookie и CSRF-cookie для браузера и возвращает
    JSON-пару токенов для нативных клиентов.
    """
    client_ip = ip_guard.get_client_ip(request)
    is_allowed, _remaining = login_rate_limiter.is_allowed(client_ip)

    if not is_allowed:
        retry_after = login_rate_limiter.get_retry_after(client_ip)
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много попыток входа. Попробуйте через {retry_after} сек.",
            headers={"Retry-After": str(retry_after)},
        )

    user = authenticate_user(db, form_data.username, form_data.password)
    if not user:
        audit_login_failed(form_data.username, client_ip)
        ip_guard.record_login_failure(db, client_ip, form_data.username)
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    login_rate_limiter.reset(client_ip)
    ip_guard.record_login_success(db, client_ip, username=user.username)
    audit_login_success(user.id, user.username, client_ip)

    user.last_login = datetime.now(timezone.utc)
    db.commit()

    token_resp = _build_token_response(user, db)
    _set_auth_cookies(response, token_resp.refresh_token)
    return token_resp


@router.post("/refresh", response_model=Token)
def refresh_token(
    request: Request,
    response: Response,
    data: Optional[RefreshRequest] = Body(default=None),
    db: Session = Depends(get_db),
):
    """
    Обновить access token с помощью refresh token.

    Поддерживает два режима:
    - JSON body ``{"refresh_token": "..."}`` (Android / API-клиенты);
    - HttpOnly cookie ``fw_refresh_token`` + заголовок ``X-CSRF-Token`` (веб-портал).
    """
    raw_refresh: Optional[str] = data.refresh_token if data else None
    using_cookie = False
    if not raw_refresh:
        raw_refresh = request.cookies.get(settings.REFRESH_COOKIE_NAME)
        using_cookie = True
        if raw_refresh:
            _verify_csrf_double_submit(request)

    if not raw_refresh:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия истекла, войдите снова",
        )

    payload = verify_refresh_token(raw_refresh)
    if payload is None:
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия истекла, войдите снова",
        )

    user_id = payload.get("user_id")
    username = payload.get("sub")

    if not user_id or not username:
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия недействительна, войдите снова",
        )

    user = db.query(UserModel).filter(UserModel.id == user_id).first()
    if not user or not user.is_active:
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Пользователь не найден или отключён",
        )

    if user.organization_id is not None and (
        user.organization is None or not user.organization.is_active
    ):
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Организация деактивирована",
        )

    if user.username != username:
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия недействительна, войдите снова",
        )

    if payload.get("auth_version", 0) != user.auth_version:
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия завершена, войдите снова",
        )

    new_refresh_token = rotate_refresh_token(db, raw_refresh, payload, user)
    if new_refresh_token is None:
        if using_cookie:
            _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия недействительна, войдите снова",
        )

    token_resp = _build_token_response(user, db, refresh_token=new_refresh_token)
    _set_auth_cookies(response, new_refresh_token)
    return token_resp


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    data: Optional[RefreshRequest] = Body(default=None),
    db: Session = Depends(get_db),
):
    """Завершить текущую сессию: погасить семейство refresh-токена и очистить cookies."""
    raw_refresh: Optional[str] = data.refresh_token if data else None
    if not raw_refresh:
        raw_refresh = request.cookies.get(settings.REFRESH_COOKIE_NAME)
        if raw_refresh and not request.headers.get("Authorization"):
            _verify_csrf_double_submit(request)

    revoked = False
    if raw_refresh:
        revoked = revoke_refresh_session_by_token(db, raw_refresh)

    _clear_auth_cookies(response)
    return {"status": "ok", "revoked": revoked}
