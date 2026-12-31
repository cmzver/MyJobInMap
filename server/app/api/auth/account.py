"""
Auth API — account
==================
Самообслуживание учётной записи: профиль, аватар, смена пароля,
настройки отчётов, разрешения и публичная отдача аватаров.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional
from uuid import uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    DeviceModel,
    NotificationModel,
    RolePermissionModel,
    TaskModel,
    UserModel,
    get_db,
    init_default_settings,
)
from app.schemas import ReportSettingsResponse, ReportSettingsUpdate, UserResponse
from app.services import (
    get_current_user_required,
    get_password_hash,
    image_optimizer,
    revoke_user_refresh_sessions,
    verify_password,
)
from app.services.audit_log import audit_log
from app.services.ip_guard import ip_guard
from app.services.role_utils import canonical_role_value, public_role_value
from app.utils import user_to_response

router = APIRouter(prefix="/api/auth", tags=["Auth"])


class ProfileUpdate(BaseModel):
    """Обновление профиля"""

    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


class PasswordChange(BaseModel):
    """Смена пароля"""

    current_password: str
    new_password: str


class PermissionsResponse(BaseModel):
    """Разрешения текущего пользователя"""

    role: str
    permissions: Dict[str, bool]


@router.get("/avatar/{user_id}/{file_name}", include_in_schema=False)
def get_user_avatar(user_id: int, file_name: str, db: Session = Depends(get_db)):
    """Получить аватар пользователя по публичному URL."""
    user = db.query(UserModel).filter(UserModel.id == user_id).first()
    if not user or not user.avatar_path:
        raise HTTPException(status_code=404, detail="Аватар не найден")

    avatar_path = Path(user.avatar_path)
    if avatar_path.name != file_name:
        raise HTTPException(status_code=404, detail="Аватар не найден")

    full_path = (settings.UPLOADS_DIR / avatar_path).resolve()
    avatars_root = (settings.UPLOADS_DIR / "avatars").resolve()
    if avatars_root not in full_path.parents:
        raise HTTPException(status_code=404, detail="Аватар не найден")
    if not full_path.exists() or not full_path.is_file():
        raise HTTPException(status_code=404, detail="Аватар не найден")

    return FileResponse(full_path)


@router.get("/me", response_model=UserResponse)
def get_me(user: UserModel = Depends(get_current_user_required)):
    """Получить текущего пользователя"""
    return user_to_response(user)


@router.patch("/profile", response_model=UserResponse)
def update_profile(
    data: ProfileUpdate,
    user: UserModel = Depends(get_current_user_required),
    db: Session = Depends(get_db),
):
    """Обновить профиль текущего пользователя"""
    if data.full_name is not None:
        user.full_name = data.full_name
    if data.email is not None:
        user.email = data.email
    if data.phone is not None:
        user.phone = data.phone

    db.commit()
    db.refresh(user)

    return user_to_response(user)


@router.post("/avatar", response_model=UserResponse)
def upload_avatar(
    avatar: UploadFile = File(...),
    user: UserModel = Depends(get_current_user_required),
    db: Session = Depends(get_db),
):
    """Загрузить аватар текущего пользователя."""
    from app.utils.uploads import (
        MAX_AVATAR_BYTES,
        read_bounded,
        validate_image_magic,
    )

    if not avatar.content_type or not avatar.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Разрешены только изображения")

    content = read_bounded(avatar, MAX_AVATAR_BYTES, status_code=400, label="Аватар")

    extension = Path(avatar.filename or "avatar").suffix.lower()
    if extension not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        raise HTTPException(
            status_code=400, detail="Поддерживаются JPG, PNG, WEBP и GIF"
        )
    validate_image_magic(content, extension)

    # Сжатие/ресайз через общий image_optimizer (как для фото заявок).
    # GIF не оптимизируется (Pillow выдал бы первый кадр) — сохраняем как есть.
    if extension != ".gif":
        content, extension, _ = image_optimizer.optimize(content, extension, db)

    avatar_dir = settings.UPLOADS_DIR / "avatars" / str(user.id)
    avatar_dir.mkdir(parents=True, exist_ok=True)

    if user.avatar_path:
        old_path = (settings.UPLOADS_DIR / user.avatar_path).resolve()
        avatars_root = (settings.UPLOADS_DIR / "avatars").resolve()
        if (
            avatars_root in old_path.parents
            and old_path.exists()
            and old_path.is_file()
        ):
            old_path.unlink(missing_ok=True)

    file_name = f"{uuid4().hex}{extension}"
    relative_path = Path("avatars") / str(user.id) / file_name
    destination = settings.UPLOADS_DIR / relative_path
    destination.write_bytes(content)

    user.avatar_path = relative_path.as_posix()
    db.commit()
    db.refresh(user)

    return user_to_response(user)


@router.patch("/password")
def change_password(
    data: PasswordChange,
    user: UserModel = Depends(get_current_user_required),
    db: Session = Depends(get_db),
):
    """Изменить пароль текущего пользователя"""
    # Проверка текущего пароля
    if not verify_password(data.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Неверный текущий пароль")

    # Валидация нового пароля
    if len(data.new_password) < 6:
        raise HTTPException(
            status_code=400, detail="Пароль должен быть не менее 6 символов"
        )

    # Обновление пароля
    user.password_hash = get_password_hash(data.new_password)
    user.auth_version += 1
    revoke_user_refresh_sessions(db, user.id)
    db.commit()

    return {"success": True, "message": "Пароль успешно изменён"}


@router.get("/report-settings", response_model=ReportSettingsResponse)
def get_report_settings(
    user: UserModel = Depends(get_current_user_required), db: Session = Depends(get_db)
):
    """Получить настройки отправки отчётов"""
    return ReportSettingsResponse(
        report_target=user.report_target or "group",
        report_contact_phone=user.report_contact_phone,
    )


class AccountDeleteRequest(BaseModel):
    """Подтверждение самоудаления/обезличивания учётной записи."""

    password: str = Field(..., min_length=1, max_length=256)


@router.get("/my-data/export")
def export_my_personal_data(
    request: Request,
    user: UserModel = Depends(get_current_user_required),
    db: Session = Depends(get_db),
):
    """Выгрузка персональных данных текущего пользователя (152-ФЗ / GDPR)."""
    devices = db.query(DeviceModel).filter(DeviceModel.user_id == user.id).all()
    assigned_tasks = (
        db.query(
            TaskModel.id, TaskModel.task_number, TaskModel.status, TaskModel.created_at
        )
        .filter(TaskModel.assigned_user_id == user.id)
        .order_by(TaskModel.id.desc())
        .limit(500)
        .all()
    )
    notifications_count = (
        db.query(NotificationModel).filter(NotificationModel.user_id == user.id).count()
    )

    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "account": {
            "id": user.id,
            "username": user.username,
            "full_name": user.full_name,
            "email": user.email,
            "phone": user.phone,
            "role": public_role_value(user.role, user.organization_id),
            "organization_id": user.organization_id,
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "last_login": user.last_login.isoformat() if user.last_login else None,
        },
        "devices": [
            {
                "id": d.id,
                "device_name": getattr(d, "device_name", None),
                "created_at": (
                    d.created_at.isoformat() if getattr(d, "created_at", None) else None
                ),
            }
            for d in devices
        ],
        "assigned_tasks_recent": [
            {
                "id": t.id,
                "task_number": t.task_number,
                "status": t.status,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in assigned_tasks
        ],
        "notifications_count": notifications_count,
    }

    audit_log(
        "personal_data_export",
        user.id,
        user.username,
        "Self-service personal data export",
        "user",
        user.id,
        ip_guard.get_client_ip(request),
    )

    return JSONResponse(
        content=payload,
        headers={
            "Content-Disposition": f'attachment; filename="fieldworker-personal-data-{user.id}.json"'
        },
    )


@router.post("/account/delete")
def delete_my_account(
    data: AccountDeleteRequest,
    request: Request,
    response: Response,
    user: UserModel = Depends(get_current_user_required),
    db: Session = Depends(get_db),
):
    """Самостоятельная деактивация и обезличивание ПДн текущего пользователя (152-ФЗ)."""
    if not verify_password(data.password, user.password_hash):
        raise HTTPException(status_code=400, detail="Неверный пароль")

    if user.role == "admin" and user.organization_id is None:
        other_superadmins = (
            db.query(UserModel)
            .filter(
                UserModel.role == "admin",
                UserModel.organization_id.is_(None),
                UserModel.is_active == True,
                UserModel.id != user.id,
            )
            .count()
        )
        if other_superadmins == 0:
            raise HTTPException(
                status_code=400,
                detail="Нельзя удалить единственного активного суперадминистратора",
            )

    if user.avatar_path:
        old_path = (settings.UPLOADS_DIR / user.avatar_path).resolve()
        avatars_root = (settings.UPLOADS_DIR / "avatars").resolve()
        if (
            avatars_root in old_path.parents
            and old_path.exists()
            and old_path.is_file()
        ):
            old_path.unlink(missing_ok=True)

    original_username = user.username
    user.full_name = "Удалённый пользователь"
    user.email = None
    user.phone = None
    user.avatar_path = None
    user.report_contact_phone = None
    user.is_active = False
    user.auth_version += 1
    revoke_user_refresh_sessions(db, user.id)
    db.commit()

    from app.api.auth.session import _clear_auth_cookies

    _clear_auth_cookies(response)
    audit_log(
        "account_self_delete",
        user.id,
        original_username,
        "Account deactivated and PII anonymized by user",
        "user",
        user.id,
        ip_guard.get_client_ip(request),
    )
    return {
        "success": True,
        "message": "Учётная запись деактивирована, персональные данные обезличены",
    }


@router.get("/permissions", response_model=PermissionsResponse)
def get_my_permissions(
    user: UserModel = Depends(get_current_user_required), db: Session = Depends(get_db)
):
    """Получить разрешения текущего пользователя"""
    from app.services.user_group_service import BASE_ACCESS_LEVELS

    canonical = canonical_role_value(user.role)
    # Встроенные роли — глобальные права (NULL), кастомные — в скоупе организации.
    org_scope = None if canonical in BASE_ACCESS_LEVELS else user.organization_id
    perms_query = db.query(RolePermissionModel).filter(
        RolePermissionModel.role == canonical,
        RolePermissionModel.organization_id == org_scope,
    )
    perms = perms_query.all()
    # Самозалечивание только при «холодной» БД — не на каждый запрос
    # (init_default_settings делает десятки SELECT по настройкам/правам/группам).
    if not perms:
        init_default_settings(db)
        perms = perms_query.all()
    permissions = {perm.permission: perm.is_allowed for perm in perms}
    return PermissionsResponse(
        role=public_role_value(user.role, user.organization_id),
        permissions=permissions,
    )


@router.patch("/report-settings", response_model=ReportSettingsResponse)
def update_report_settings(
    settings: ReportSettingsUpdate,
    user: UserModel = Depends(get_current_user_required),
    db: Session = Depends(get_db),
):
    """Обновить настройки отправки отчётов"""
    if settings.report_target not in ("group", "contact", "none"):
        raise HTTPException(
            status_code=400, detail="Неизвестный способ отправки отчёта"
        )

    if settings.report_target == "contact" and not settings.report_contact_phone:
        raise HTTPException(
            status_code=400, detail="Укажите телефон для отправки отчёта контакту"
        )

    user.report_target = settings.report_target
    user.report_contact_phone = settings.report_contact_phone

    db.commit()
    db.refresh(user)

    return ReportSettingsResponse(
        report_target=user.report_target,
        report_contact_phone=user.report_contact_phone,
    )
