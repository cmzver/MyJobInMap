"""
User Service
============
Бизнес-логика управления пользователями (CRUD) с учётом мультитенантности,
ограничений ролей org-admin, лимита пользователей организации и аудита.

Роутеры (app/api/admin/users.py) — тонкие контроллеры поверх этого сервиса.
"""

import logging
from datetime import timezone
from decimal import Decimal
from typing import List

from fastapi import Depends
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import TaskModel, UserModel, UserRole, get_db
from app.schemas import UserCreate, UserStatsResponse, UserUpdate
from app.services.analytics_periods import resolve_analytics_period
from app.services.audit_log import (
    audit_user_created,
    audit_user_deleted,
    audit_user_updated,
)
from app.services.auth import get_password_hash
from app.services.role_utils import canonical_role_value
from app.services.tenant_filter import TenantFilter
from app.services.user_group_service import is_valid_role

logger = logging.getLogger(__name__)


class UserServiceError(Exception):
    """Базовое исключение сервиса пользователей."""

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(self.message)


class UserService:
    """Управление пользователями с учётом прав актора и мультитенантности."""

    def __init__(self, db: Session):
        self.db = db

    def list_users(self, actor: UserModel) -> List[UserModel]:
        """Все пользователи в области видимости актора."""
        tenant = TenantFilter(actor)
        return tenant.apply(self.db.query(UserModel), UserModel).all()

    def list_workers(self, actor: UserModel) -> List[UserModel]:
        """Активные пользователи, доступные для назначения.

        Это все активные не-админы: встроенные worker/dispatcher и кастомные
        группы (их base_access ограничен dispatcher/worker, т.е. они назначаемы).
        """
        tenant = TenantFilter(actor)
        return (
            tenant.apply(self.db.query(UserModel), UserModel)
            .filter(
                UserModel.role != UserRole.ADMIN.value,
                UserModel.is_active == True,
            )
            .all()
        )

    def get_stats(self, actor: UserModel, user_id: int) -> UserStatsResponse:
        """Статистика пользователя по заявкам (SQL-агрегация без загрузки всех строк в RAM)."""
        from sqlalchemy import case, func

        user = self.db.query(UserModel).filter(UserModel.id == user_id).first()
        if not user:
            raise UserServiceError("Пользователь не найден", 404)

        tenant = TenantFilter(actor)
        tenant.enforce_access(user)

        # «Этот месяц/неделя» — по календарю бизнеса, как в аналитике.
        # В БД колонка completed_at хранит naive UTC — приводим границы к naive UTC.
        start_of_month, _, _ = resolve_analytics_period("month", None, None)
        start_of_week, _, _ = resolve_analytics_period("week", None, None)
        month_naive = start_of_month.astimezone(timezone.utc).replace(tzinfo=None)
        week_naive = start_of_week.astimezone(timezone.utc).replace(tzinfo=None)

        is_done = TaskModel.status == "DONE"
        is_paid_done = is_done & (TaskModel.is_paid == True)
        amount = func.coalesce(TaskModel.payment_amount, 0)

        row = (
            tenant.apply(
                self.db.query(
                    func.count(TaskModel.id),
                    func.coalesce(func.sum(case((is_done, 1), else_=0)), 0),
                    func.coalesce(
                        func.sum(case((TaskModel.status == "IN_PROGRESS", 1), else_=0)),
                        0,
                    ),
                    func.coalesce(
                        func.sum(case((TaskModel.status == "NEW", 1), else_=0)), 0
                    ),
                    func.coalesce(func.sum(case((is_paid_done, amount), else_=0)), 0),
                    func.coalesce(func.sum(case((is_paid_done, 1), else_=0)), 0),
                    func.coalesce(
                        func.sum(case((TaskModel.is_remote == True, 1), else_=0)), 0
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (is_done & (TaskModel.completed_at >= month_naive), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    is_paid_done
                                    & (TaskModel.completed_at >= month_naive),
                                    amount,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (is_done & (TaskModel.completed_at >= week_naive), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    is_paid_done
                                    & (TaskModel.completed_at >= week_naive),
                                    amount,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                ),
                TaskModel,
            )
            .filter(TaskModel.assigned_user_id == user_id)
            .one()
        )

        return UserStatsResponse(
            user_id=user.id,
            username=user.username,
            full_name=user.full_name or "",
            total_tasks=int(row[0] or 0),
            completed_tasks=int(row[1] or 0),
            in_progress_tasks=int(row[2] or 0),
            new_tasks=int(row[3] or 0),
            total_earnings=Decimal(str(row[4] or 0)),
            paid_tasks_count=int(row[5] or 0),
            remote_tasks_count=int(row[6] or 0),
            completed_this_month=int(row[7] or 0),
            earnings_this_month=Decimal(str(row[8] or 0)),
            completed_this_week=int(row[9] or 0),
            earnings_this_week=Decimal(str(row[10] or 0)),
        )

    def _get_or_404(self, user_id: int) -> UserModel:
        user = self.db.query(UserModel).filter(UserModel.id == user_id).first()
        if not user:
            raise UserServiceError("Пользователь не найден", 404)
        return user

    def create(self, actor: UserModel, data: UserCreate) -> UserModel:
        """Создать пользователя.

        Org-admin не может создавать admin и ограничен лимитом организации;
        суперадмин может задать organization_id явно.
        """
        existing = (
            self.db.query(UserModel).filter(UserModel.username == data.username).first()
        )
        if existing:
            raise UserServiceError("Пользователь с таким логином уже есть", 400)

        tenant = TenantFilter(actor)
        # Целевая организация пользователя (для валидации кастомной роли в скоупе).
        if tenant.is_superadmin:
            target_org_id = (
                None if data.role == UserRole.SUPERADMIN else data.organization_id
            )
        else:
            target_org_id = actor.organization_id
        if not is_valid_role(self.db, data.role, target_org_id):
            raise UserServiceError("Несуществующая группа (роль)", 400)
        requested_role = canonical_role_value(data.role)

        if not tenant.is_superadmin:
            if requested_role == UserRole.ADMIN.value:
                raise UserServiceError(
                    "Администратор организации не может создавать системных администраторов",
                    403,
                )
            if actor.organization and actor.organization.max_users:
                current_count = (
                    self.db.query(UserModel)
                    .filter(UserModel.organization_id == actor.organization_id)
                    .count()
                )
                if current_count >= actor.organization.max_users:
                    raise UserServiceError(
                        "Достигнут лимит пользователей организации "
                        f"({actor.organization.max_users})",
                        400,
                    )

        user = UserModel(
            username=data.username,
            password_hash=get_password_hash(data.password),
            full_name=data.full_name,
            email=data.email,
            phone=data.phone,
            role=requested_role,
        )
        # Привязка к организации:
        # - Суперадмин может указать organization_id явно
        # - Org-admin автоматически привязывает к своей организации
        if requested_role == UserRole.ADMIN.value and data.role == UserRole.SUPERADMIN:
            user.organization_id = None
        elif tenant.is_superadmin and data.organization_id:
            user.organization_id = data.organization_id
        else:
            tenant.set_org_id(user)

        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)

        audit_user_created(actor.id, actor.username, user.id, user.username)
        return user

    def update(self, actor: UserModel, user_id: int, data: UserUpdate) -> UserModel:
        """Обновить пользователя. Org-admin ограничен своей организацией и ролями."""
        user = self._get_or_404(user_id)

        tenant = TenantFilter(actor)
        if data.role is not None and not is_valid_role(
            self.db, data.role, user.organization_id
        ):
            raise UserServiceError("Несуществующая группа (роль)", 400)
        requested_role = (
            canonical_role_value(data.role) if data.role is not None else None
        )
        if not tenant.is_superadmin:
            tenant.enforce_access(user)
            if requested_role == UserRole.ADMIN.value:
                raise UserServiceError(
                    "Администратор организации не может назначать роль системного администратора",
                    403,
                )

        if data.username is not None:
            new_username = data.username.strip()
            if not new_username:
                raise UserServiceError("Логин не может быть пустым", 400)
            existing_user = (
                self.db.query(UserModel)
                .filter(
                    UserModel.username == new_username,
                    UserModel.id != user.id,
                )
                .first()
            )
            if existing_user:
                raise UserServiceError("Пользователь с таким логином уже есть", 400)
            user.username = new_username

        if data.password is not None:
            if not data.password:
                raise UserServiceError("Пароль не может быть пустым", 400)
            user.password_hash = get_password_hash(data.password)
            user.auth_version += 1
            # Import локальный, чтобы не создавать цикл services.auth ↔ user_service.
            from app.services.auth import revoke_user_refresh_sessions

            revoke_user_refresh_sessions(self.db, user.id)

        if data.full_name is not None:
            user.full_name = data.full_name
        if data.email is not None:
            user.email = data.email
        if data.phone is not None:
            user.phone = data.phone
        if data.role is not None:
            user.role = requested_role
            if data.role == UserRole.SUPERADMIN:
                user.organization_id = None
        if data.is_active is not None:
            user.is_active = data.is_active

        self.db.commit()
        self.db.refresh(user)

        dumped_changes = data.model_dump(exclude_unset=True)
        if "password" in dumped_changes:
            dumped_changes["password"] = "***"

        audit_user_updated(
            actor.id,
            actor.username,
            user_id,
            str(dumped_changes),
        )
        return user

    def delete(self, actor: UserModel, user_id: int) -> None:
        """Удалить пользователя. Org-admin ограничен своей организацией."""
        if user_id == actor.id:
            raise UserServiceError("Нельзя удалить самого себя", 400)

        user = self._get_or_404(user_id)

        tenant = TenantFilter(actor)
        if not tenant.is_superadmin:
            tenant.enforce_access(user)

        from app.models.operations import MaterialStockModel

        if (
            self.db.query(MaterialStockModel.id)
            .filter(
                MaterialStockModel.user_id == user_id, MaterialStockModel.quantity > 0
            )
            .first()
        ):
            raise UserServiceError(
                "Сначала спишите остатки материалов пользователя или деактивируйте его",
                409,
            )
        username = user.username
        self.db.delete(user)
        try:
            self.db.commit()
        except IntegrityError:
            # На пользователя ссылаются его сообщения, комментарии, акты и т.п. —
            # удаление сломало бы историю. Отвечаем понятно вместо 500.
            self.db.rollback()
            raise UserServiceError(
                "У пользователя есть история работы (комментарии, сообщения, "
                "документы) — удалить нельзя, деактивируйте его",
                409,
            )
        audit_user_deleted(actor.id, actor.username, user_id, username)


def get_user_service(db: Session = Depends(get_db)) -> UserService:
    return UserService(db)
