"""
Tasks API — core
================
CRUD заявок, список с фильтрами/сортировкой, сводка, смена статуса,
плановая дата и назначение исполнителя.
"""

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session, joinedload, selectinload, subqueryload

from app.api.addresses import build_task_filters_for_address
from app.api.deps import TaskAccess, require_task_access
from app.models import (
    CommentModel,
    NotificationModel,
    TaskModel,
    TaskStatus,
    UserModel,
    get_db,
)
from app.models.address import AddressModel
from app.schemas import (
    PaginatedResponse,
    PlannedDateUpdate,
    RelatedTasksResponse,
    RepeatMarkRequest,
    TaskAssignRequest,
    TaskCreate,
    TaskIdsResponse,
    TaskListResponse,
    TaskResponse,
    TaskStatusUpdate,
    TaskSummaryResponse,
)
from app.schemas.dispatch import DispatchOverview, DispatchRow
from app.schemas.task import LastApplicant
from app.services import (
    TaskService,
    TaskServiceError,
    chat_service,
    check_permission,
    get_task_service,
    metrics,
    require_permission,
)
from app.services.idempotency import (
    IdempotencyKey,
    cached_response,
    stage_response,
)
from app.services.notification_service import (
    broadcast_created_notification_async,
    create_task_assignment_notification,
    notification_broadcast_payload,
)
from app.services.repeat_detector import (
    DUPLICATE,
    RepeatMarkError,
    _conflict,
    _place_parts,
    address_key,
    find_related,
    mark_repeat,
)
from app.services.role_utils import is_dispatcher_or_admin_user, is_worker_user
from app.services.tenant_filter import TenantFilter
from app.services.websocket_manager import (
    broadcast_chat_message,
    broadcast_task_assigned,
    broadcast_task_created,
    broadcast_task_deleted,
    broadcast_task_status_changed,
)
from app.utils import (
    get_priority_rank,
    get_status_display_name,
    normalize_priority_value,
    priority_rank_expr,
    task_to_list_response,
    task_to_response,
)

router = APIRouter(prefix="/api/tasks", tags=["Tasks"])
logger = logging.getLogger(__name__)


@router.post("", response_model=TaskResponse)
def create_task(
    task: TaskCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("create_tasks")),
    idempotency_key: IdempotencyKey = None,
    task_service=Depends(get_task_service),
):
    """Создать новую заявку (поддерживает Idempotency-Key против дублей при ретрае)."""
    scope = "task:create"
    cached = cached_response(db, user.id, idempotency_key, scope)
    if cached is not None:
        return cached

    if task.assigned_user_id and not check_permission(db, user, "assign_tasks"):
        raise HTTPException(status_code=403, detail="Нет прав на назначение задач")

    # Multi-tenant: проверка лимита заявок организации
    if user.organization_id and user.organization:
        org = user.organization
        if org.max_tasks:
            current_count = (
                db.query(func.count(TaskModel.id))
                .filter(TaskModel.organization_id == user.organization_id)
                .scalar()
                or 0
            )
            if current_count >= org.max_tasks:
                raise HTTPException(
                    status_code=400,
                    detail=f"Достигнут лимит заявок организации ({org.max_tasks})",
                )

    try:
        db_task = task_service.create(task, user=user)
        assignment_notifications = []
        assigned_to = None
        if db_task.assigned_user_id:
            assigned_to = db.get(UserModel, db_task.assigned_user_id)
            if assigned_to:
                assignment_notifications = create_task_assignment_notification(
                    db=db,
                    task=db_task,
                    assigned_to=assigned_to,
                    assigned_by=user,
                    commit=False,
                    send_push=True,
                )
        response_obj = task_to_response(db_task)
        stage_response(db, user.id, idempotency_key, scope, response_obj)
        db.commit()
        db.refresh(db_task)
    except IntegrityError:
        db.rollback()
        cached = cached_response(db, user.id, idempotency_key, scope)
        if cached is not None:
            return cached
        raise
    except TaskServiceError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except Exception:
        db.rollback()
        raise

    logger.info(f"Заявка №{db_task.task_number} создана")
    metrics.record_task_created(db_task.priority)
    for notification in assignment_notifications:
        notification_user_id, notification_event = notification_broadcast_payload(
            notification
        )
        background_tasks.add_task(
            broadcast_created_notification_async,
            notification_user_id,
            notification_event,
        )

    # WebSocket broadcast
    background_tasks.add_task(
        broadcast_task_created,
        task_id=db_task.id,
        task_number=db_task.task_number or "",
        title=db_task.title or "",
        user_id=user.id,
        organization_id=db_task.organization_id,
        task_user_ids=[db_task.assigned_user_id],
    )

    return task_to_response(db_task)


def filtered_tasks(
    status: List[TaskStatus] = Query(default=[]),
    priority: List[str] = Query(default=[]),
    assignee_id: List[int] = Query(default=[]),
    unassigned: bool = False,
    search: Optional[str] = None,
    address_id: Optional[int] = None,
    updated_since: Optional[datetime] = Query(
        None,
        description=(
            "Только заявки, изменённые не раньше этого момента (UTC) — для "
            "инкрементальной синхронизации. Порядок: updated_at, id по возрастанию."
        ),
    ),
    planned_date_from: Optional[date] = Query(
        None, description="Плановая дата не раньше этого дня (локальная дата)."
    ),
    planned_date_to: Optional[date] = Query(
        None, description="Плановая дата не позже этого дня, включительно."
    ),
    repeat_kind: List[Literal["duplicate", "return"]] = Query(
        default=[], description="Только повторы этого вида (дубли, возвраты)."
    ),
    due: Optional[Literal["overdue", "soon"]] = Query(
        None,
        description=(
            "Открытые заявки со сроком: overdue — истёк, soon — истекает в "
            "ближайшие 24 часа."
        ),
    ),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("view_tasks")),
):
    """Получить список заявок с пагинацией

    Требует авторизации. Возвращает 401 если пользователь не авторизован или удалён.

    - Workers: видят только свои заявки
    - Dispatchers/Admins: видят все заявки (можно фильтровать по assignee_id)
    """
    # Проверка права на просмотр заявок

    query = db.query(TaskModel)

    # Multi-tenant: фильтрация по организации
    tenant = TenantFilter(user)
    query = tenant.apply(query, TaskModel)

    if status:
        query = query.filter(TaskModel.status.in_([item.value for item in status]))

    if priority:
        priority_values = []
        for raw_priority in priority:
            try:
                normalized_priority = normalize_priority_value(
                    raw_priority, default=None, strict=True
                )
            except ValueError:
                normalized_priority = None
            if normalized_priority:
                rank = get_priority_rank(normalized_priority)
                # priority — VARCHAR (после миграции priority→string). Сравниваем
                # только со строками: имя ("CURRENT") и числовой ранг как строка
                # ("2") для legacy-строк. Голый int сломал бы Postgres
                # (varchar = integer) и на строковой колонке бесполезен.
                priority_values.extend([normalized_priority, str(rank)])
        if priority_values:
            query = query.filter(TaskModel.priority.in_(priority_values))

    if search:
        base = search.strip()
        like_pat = f"%{base}%"
        like_clauses = [
            TaskModel.task_number.ilike(like_pat),
            TaskModel.title.ilike(like_pat),
            TaskModel.raw_address.ilike(like_pat),
            TaskModel.description.ilike(like_pat),
            TaskModel.customer_name.ilike(like_pat),
            TaskModel.customer_phone.ilike(like_pat),
        ]
        query = query.filter(or_(*like_clauses))

    if address_id:
        address = (
            tenant.apply(db.query(AddressModel), AddressModel)
            .filter(AddressModel.id == address_id)
            .first()
        )
        if address:
            filters = build_task_filters_for_address(address)
            if filters:
                query = query.filter(or_(*filters))
        else:
            query = query.filter(TaskModel.id == -1)

    # Workers see only their tasks
    # Dispatchers and Admins can see all (optionally filter by assignee_id)
    if is_worker_user(user):
        query = query.filter(TaskModel.assigned_user_id == user.id)
    elif unassigned or assignee_id:
        conditions = (
            [TaskModel.assigned_user_id.in_(assignee_id)] if assignee_id else []
        )
        if unassigned:
            conditions.append(TaskModel.assigned_user_id.is_(None))
        query = query.filter(or_(*conditions))
    # else: admin/dispatcher without filter - show all

    if updated_since is not None:
        query = query.filter(TaskModel.updated_at >= _to_naive_utc(updated_since))

    # planned_date — наивное локальное время, как его ввёл пользователь
    if planned_date_from is not None:
        query = query.filter(
            TaskModel.planned_date >= datetime.combine(planned_date_from, time.min)
        )
    if planned_date_to is not None:
        query = query.filter(
            TaskModel.planned_date
            < datetime.combine(planned_date_to + timedelta(days=1), time.min)
        )

    if repeat_kind:
        query = query.filter(TaskModel.repeat_kind.in_(repeat_kind))

    if due is not None:
        now = _to_naive_utc(datetime.now(timezone.utc))
        query = query.filter(
            TaskModel.status.in_([TaskStatus.NEW.value, TaskStatus.IN_PROGRESS.value])
        )
        if due == "overdue":
            query = query.filter(TaskModel.due_at < now)
        else:
            query = query.filter(
                TaskModel.due_at >= now, TaskModel.due_at < now + timedelta(hours=24)
            )

    return query


@router.get("", response_model=PaginatedResponse[TaskListResponse])
def get_tasks(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    sort: Optional[str] = None,
    updated_since: Optional[datetime] = None,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("view_tasks")),
    query=Depends(filtered_tasks),
):
    """Список заявок с теми же фильтрами и правами, что у сводки."""
    # Считаем общее количество
    total = query.count()

    sort_value = (sort or "").strip().lower()

    if updated_since is not None:
        # Стабильный порядок для курсора клиента: страницы не «плывут», если
        # во время выгрузки кто-то поменял приоритет/статус.
        order_by = [TaskModel.updated_at.asc(), TaskModel.id.asc()]
    elif sort_value == "created_at_asc":
        # Явная сортировка по дате — без поднятия непрочитанных, чтобы
        # порядок соответствовал выбранному пользователем «по дате».
        order_by = [TaskModel.created_at.asc()]
    elif sort_value == "created_at_desc":
        order_by = [TaskModel.created_at.desc()]
    elif sort_value == "due_at_asc":
        # Сначала самые горящие; без срока — в конце.
        order_by = [
            TaskModel.due_at.is_(None),
            TaskModel.due_at.asc(),
            TaskModel.id.asc(),
        ]
    else:
        # Дефолтная (без явного sort) «умная» сортировка: заявки с
        # непрочитанными уведомлениями и более высоким приоритетом — наверх.
        prioritize_unread_notifications = is_dispatcher_or_admin_user(user)
        has_unread_task_notification = (
            db.query(NotificationModel.id)
            .filter(
                NotificationModel.user_id == user.id,
                NotificationModel.task_id == TaskModel.id,
                NotificationModel.is_read.is_(False),
            )
            .exists()
        )
        order_by = [
            *(
                [case((has_unread_task_notification, 0), else_=1)]
                if prioritize_unread_notifications
                else []
            ),
            priority_rank_expr(TaskModel.priority).desc(),
            TaskModel.created_at.desc(),
        ]

    # Применяем пагинацию + eager loading для устранения N+1
    tasks = (
        query.options(
            joinedload(TaskModel.assigned_user),
            joinedload(TaskModel.created_by),
            subqueryload(TaskModel.comments),
            selectinload(TaskModel.repeat_of).options(
                joinedload(TaskModel.assigned_user),
                selectinload(TaskModel.comments),
            ),
        )
        .order_by(*order_by)
        .offset((page - 1) * size)
        .limit(size)
        .all()
    )

    return PaginatedResponse(
        items=[task_to_list_response(t) for t in tasks],
        total=total,
        page=page,
        size=size,
        pages=(total + size - 1) // size,
    )


@router.get("/dispatch", response_model=DispatchOverview)
def get_dispatch_overview(query=Depends(filtered_tasks)):
    """Нагрузка по всему отфильтрованному результату, без пагинации."""
    active = TaskModel.status.in_(["NEW", "IN_PROGRESS"])
    urgent = TaskModel.priority.in_(["URGENT", "EMERGENCY", "3", "4"])
    aggregates = (
        query.with_entities(
            TaskModel.assigned_user_id,
            func.count(TaskModel.id).label("total"),
            *[
                func.sum(case((TaskModel.status == status.value, 1), else_=0)).label(
                    status.value
                )
                for status in TaskStatus
            ],
            func.sum(case((active, 1), else_=0)).label("active"),
            func.sum(case((active & urgent, 1), else_=0)).label("urgent"),
        )
        .group_by(TaskModel.assigned_user_id)
        .all()
    )
    ids = [
        row.assigned_user_id for row in aggregates if row.assigned_user_id is not None
    ]
    users = {
        u.id: (u.full_name or u.username)
        for u in query.session.query(UserModel).filter(UserModel.id.in_(ids)).all()
    }
    rows = [
        DispatchRow(
            key=(
                str(row.assigned_user_id)
                if row.assigned_user_id is not None
                else "unassigned"
            ),
            assigneeId=row.assigned_user_id,
            assigneeName=users.get(row.assigned_user_id, "Не назначен"),
            counts={
                status.value: getattr(row, status.value) or 0 for status in TaskStatus
            },
            active=row.active or 0,
            urgent=row.urgent or 0,
            total=row.total,
        )
        for row in aggregates
    ]
    rows.sort(
        key=lambda row: (row.assigneeId is not None, -row.active, row.assigneeName)
    )
    return DispatchOverview(rows=rows, total=sum(row.total for row in rows))


def _to_naive_utc(value: datetime) -> datetime:
    """updated_at хранится как naive UTC; клиент может прислать время со смещением."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


@router.get("/ids", response_model=TaskIdsResponse)
def get_task_ids(
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("view_tasks")),
):
    """ID всех видимых пользователю заявок (тот же скоуп, что у списка).

    Дешёвая пара к ``updated_since``: по изменённым заявкам клиент не узнает об
    удалённых и переназначенных — их он вычищает, сверяясь с этим списком.
    """
    query = TenantFilter(user).apply(db.query(TaskModel.id), TaskModel)
    if is_worker_user(user):
        query = query.filter(TaskModel.assigned_user_id == user.id)
    return TaskIdsResponse(ids=[row[0] for row in query.all()])


@router.get("/summary", response_model=TaskSummaryResponse)
def get_tasks_summary(
    status: Optional[TaskStatus] = None,
    assignee_id: Optional[int] = None,
    service: TaskService = Depends(get_task_service),
    user: UserModel = Depends(require_permission("view_tasks")),
):
    """Агрегированная сводка по заявкам (количества по статусам/приоритетам)."""
    return service.get_summary(
        user,
        status=status.value if status else None,
        assignee_id=assignee_id,
    )


@router.get("/related", response_model=RelatedTasksResponse)
def get_related_tasks(
    task_id: Optional[int] = Query(
        None, description="История места этой заявки (сама она в ответ не входит)"
    ),
    address: Optional[str] = Query(
        None, max_length=500, description="Адрес ещё не созданной заявки"
    ),
    system_id: Optional[int] = None,
    system_type: Optional[str] = Query(None, max_length=50),
    db: Session = Depends(get_db),
    service: TaskService = Depends(get_task_service),
    user: UserModel = Depends(require_permission("view_tasks")),
):
    """Заявки на том же месте (адрес + система): открытые, недавно закрытые
    и последние. Для подсказки «на этом адресе уже есть…» в форме и для
    истории адреса в карточке. Мастер видит только свои заявки."""
    worker_id = user.id if is_worker_user(user) else None
    if task_id is not None:
        task = (
            TenantFilter(user)
            .apply(db.query(TaskModel), TaskModel)
            .filter(TaskModel.id == task_id)
            .first()
        )
        if task is None or (
            worker_id is not None and task.assigned_user_id != worker_id
        ):
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        probe, organization_id = task, task.organization_id
    elif address and address.strip():
        organization_id = user.organization_id
        book_address = service.match_address_book(address, organization_id)
        probe = SimpleNamespace(
            id=None,
            raw_address=address,
            address_id=book_address.id if book_address else None,
            address_key=address_key(address),
            system_id=system_id,
            system_type=system_type,
        )
    else:
        raise HTTPException(status_code=400, detail="Укажите task_id или address")

    related = find_related(db, probe, organization_id, assigned_user_id=worker_id)
    return RelatedTasksResponse(
        window_days=related["window_days"],
        **{
            name: [_related_item(t) for t in related[name]]
            for name in ("open_tasks", "recently_closed", "history")
        },
    )


def _related_item(task: TaskModel) -> dict:
    return {
        "id": task.id,
        "task_number": task.task_number or f"Z-{task.id:05d}",
        "title": task.title,
        "status": task.status,
        "defect_type": task.defect_type,
        "created_at": task.created_at,
        "completed_at": task.completed_at,
        "assigned_user_name": (
            (task.assigned_user.full_name or task.assigned_user.username)
            if task.assigned_user
            else None
        ),
    }


_APARTMENT_RE = re.compile(
    r"(?:^|[\s,])(?:кв|квартира)\.?\s*(\d+[а-яa-z]?)", re.IGNORECASE
)


def _apartment(raw_address: Optional[str]) -> str:
    match = _APARTMENT_RE.search(raw_address or "")
    return match.group(1).lower() if match else ""


@router.get("/last-applicant", response_model=Optional[LastApplicant])
def get_last_applicant(
    address: str = Query(..., max_length=500, description="Адрес новой заявки"),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("view_tasks")),
):
    """Заявитель последней заявки с того же места — чтобы при повторном
    звонке не вводить имя и телефон заново.

    Место — улица и дом (как у поиска повторов), квартира должна совпасть
    (нет квартиры — тоже совпадение), город и корпус — не противоречить.
    Только диспетчер и администратор: мастеру чужие заявители не положены.
    """
    if not is_dispatcher_or_admin_user(user):
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    key = address_key(address)
    if key is None:
        return None
    apartment = _apartment(address)
    city, corpus = _place_parts(address)
    candidates = (
        TenantFilter(user)
        .apply(db.query(TaskModel), TaskModel)
        .filter(
            TaskModel.address_key == key,
            or_(
                func.coalesce(TaskModel.customer_phone, "") != "",
                func.coalesce(TaskModel.customer_name, "") != "",
            ),
        )
        .order_by(TaskModel.created_at.desc())
        .limit(50)
        .all()
    )
    for task in candidates:
        if _apartment(task.raw_address) != apartment:
            continue
        other_city, other_corpus = _place_parts(task.raw_address or "")
        if _conflict(city, other_city) or _conflict(corpus, other_corpus):
            continue
        return LastApplicant(
            customer_name=task.customer_name,
            customer_phone=task.customer_phone,
            task_id=task.id,
            task_number=task.task_number or f"Z-{task.id:05d}",
            created_at=task.created_at,
        )
    return None


@router.get("/{task_id}", response_model=TaskResponse)
def get_task(
    task_id: int,
    access: TaskAccess = Depends(
        require_task_access("view_tasks", worker_detail="Нет доступа к этой заявке")
    ),
):
    """Получить заявку по ID"""

    return task_to_response(access.task)


@router.put("/{task_id}/repeat-of", response_model=TaskResponse)
def mark_task_repeat(
    payload: RepeatMarkRequest,
    access: TaskAccess = Depends(
        require_task_access("edit_tasks", worker_detail="Нет доступа к этой заявке")
    ),
    db: Session = Depends(get_db),
):
    """Отметить заявку повтором или дублем другой (той же организации) или
    снять отметку.

    Автоматически повторы не определяются — их отмечает диспетчер. Отметка и
    её снятие пишутся в историю заявки."""
    task, user = access.task, access.user
    original = None
    if payload.original_task_id is not None:
        original = (
            TenantFilter(user)
            .apply(db.query(TaskModel), TaskModel)
            .filter(
                TaskModel.id == payload.original_task_id,
                TaskModel.organization_id == task.organization_id,
            )
            .first()
        )
        if original is None:
            raise HTTPException(status_code=404, detail="Исходная заявка не найдена")

    before = (task.repeat_of, task.repeat_kind) if task.repeat_of else None
    try:
        mark_repeat(db, task, original, payload.kind)
    except RepeatMarkError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    after = (task.repeat_of, task.repeat_kind) if task.repeat_of else None

    def _label(mark) -> str:
        kind_name = "дубль" if mark[1] == DUPLICATE else "повтор"
        return f"{kind_name} заявки №{mark[0].task_number or mark[0].id}"

    if (before and (before[0].id, before[1])) != (after and (after[0].id, after[1])):
        text = (
            f"Отмечена как {_label(after)}"
            if after is not None
            else f"Снята отметка «{_label(before)}»"
        )
        db.add(
            CommentModel(
                task_id=task.id,
                text=text,
                author=user.full_name or user.username,
                author_id=user.id,
            )
        )
        task.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(task)
    return task_to_response(task)


@router.patch("/{task_id}/status", response_model=TaskResponse)
def update_task_status(
    task_id: int,
    background_tasks: BackgroundTasks,
    status_update: TaskStatusUpdate,
    access: TaskAccess = Depends(
        require_task_access(
            "change_task_status", worker_detail="Нет доступа к этой заявке"
        )
    ),
    idempotency_key: IdempotencyKey = None,
    task_service=Depends(get_task_service),
):
    """Изменить статус заявки."""

    task_service.db.refresh(access.task, with_for_update={"of": TaskModel})
    scope = f"status:{task_id}"
    cached = cached_response(task_service.db, access.user.id, idempotency_key, scope)
    if cached is not None:
        return cached

    enforce_version(access.task, status_update.expected_version)
    old_status = access.task.status
    try:
        updated_task = task_service.update_status(
            task_id=task_id,
            new_status=status_update.status.value,
            comment_text=status_update.comment,
            user=access.user,
            before_commit=lambda task: stage_response(
                task_service.db,
                access.user.id,
                idempotency_key,
                scope,
                task_to_response(task),
            ),
        )
    except TaskServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    # WebSocket broadcast
    background_tasks.add_task(
        broadcast_task_status_changed,
        task_id=task_id,
        task_number=updated_task.task_number or "",
        old_status=old_status,
        new_status=status_update.status.value,
        user_id=access.user.id,
        organization_id=updated_task.organization_id,
        task_user_ids=[updated_task.assigned_user_id],
    )

    # Системное сообщение в чат заявки (если он существует) + realtime-доставка.
    if old_status != status_update.status.value:
        system_text = (
            f"Статус изменён: {get_status_display_name(old_status)} → "
            f"{get_status_display_name(status_update.status.value)}"
        )
        posted = chat_service.post_task_system_message(
            task_service.db, task_id, access.user.id, system_text
        )
        if posted is not None:
            conv, message_response, member_ids = posted
            background_tasks.add_task(
                broadcast_chat_message,
                member_user_ids=member_ids,
                conversation_id=conv.id,
                message_data=message_response.model_dump(mode="json"),
            )

    response = task_to_response(updated_task)
    return response


@router.delete("/{task_id}")
def delete_task(
    background_tasks: BackgroundTasks,
    task_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("delete_tasks")),
    task_service=Depends(get_task_service),
):
    """Удалить заявку"""
    tenant = TenantFilter(user)

    # Сохраняем номер заявки до удаления
    task_obj = db.query(TaskModel).filter(TaskModel.id == task_id).first()
    if task_obj:
        tenant.enforce_access(task_obj, detail="Нет доступа к этой заявке")
    task_number = task_obj.task_number if task_obj else ""
    task_assignee_id = task_obj.assigned_user_id if task_obj else None
    try:
        task_service.delete(task_id)
    except TaskServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    # WebSocket broadcast
    background_tasks.add_task(
        broadcast_task_deleted,
        task_id=task_id,
        task_number=task_number,
        user_id=user.id,
        organization_id=task_obj.organization_id if task_obj else None,
        task_user_ids=[task_assignee_id],
    )

    return {"message": "Task deleted", "id": task_id}


@router.patch("/{task_id}/planned-date", response_model=TaskListResponse)
def update_planned_date(
    task_id: int,
    planned_date_update: PlannedDateUpdate,
    access: TaskAccess = Depends(
        require_task_access("edit_tasks", worker_detail="Нет доступа к этой заявке")
    ),
    idempotency_key: IdempotencyKey = None,
    task_service=Depends(get_task_service),
):
    """Изменить плановую дату заявки."""

    task_service.db.refresh(access.task, with_for_update={"of": TaskModel})
    scope = f"planned_date:{task_id}"
    cached = cached_response(task_service.db, access.user.id, idempotency_key, scope)
    if cached is not None:
        return cached

    enforce_version(access.task, planned_date_update.expected_version)
    try:
        updated_task = task_service.update_planned_date(
            task_id=task_id,
            planned_date=planned_date_update.planned_date,
            user=access.user,
            before_commit=lambda task: stage_response(
                task_service.db,
                access.user.id,
                idempotency_key,
                scope,
                task_to_list_response(task),
            ),
        )
    except TaskServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    response = task_to_list_response(updated_task)
    return response


@router.patch("/{task_id}/assign", response_model=TaskResponse)
def assign_task(
    background_tasks: BackgroundTasks,
    task_id: int,
    assignee_data: TaskAssignRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("assign_tasks")),
    task_service=Depends(get_task_service),
):
    """Назначить заявку исполнителю."""
    tenant = TenantFilter(user)
    task_obj = db.query(TaskModel).filter(TaskModel.id == task_id).first()
    if not task_obj:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    tenant.enforce_access(task_obj, detail="Нет доступа к этой заявке")

    if assignee_data.assigned_user_id is not None:
        assignee = (
            db.query(UserModel)
            .filter(UserModel.id == assignee_data.assigned_user_id)
            .first()
        )
        if not assignee:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        tenant.enforce_access(
            assignee, detail="Нельзя назначить пользователя из другой организации"
        )

    previous_assignee_id = task_obj.assigned_user_id
    try:
        task = task_service.assign(task_id, assignee_data.assigned_user_id, user)
    except TaskServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    # WebSocket broadcast
    if assignee_data.assigned_user_id:
        assignee = (
            db.query(UserModel)
            .filter(UserModel.id == assignee_data.assigned_user_id)
            .first()
        )
        assignee_name = (assignee.full_name or assignee.username) if assignee else ""
        background_tasks.add_task(
            broadcast_task_assigned,
            task_id=task_id,
            task_number=task.task_number or "",
            assigned_user_id=assignee_data.assigned_user_id,
            assigned_user_name=assignee_name,
            user_id=user.id,
            organization_id=task.organization_id,
            task_user_ids=[task.assigned_user_id, previous_assignee_id],
        )

    return task_to_response(task)


def enforce_version(task: TaskModel, expected: Optional[int]) -> None:
    if expected is not None and task.version != expected:
        raise HTTPException(
            409,
            detail={
                "code": "task_conflict",
                "message": "Заявка изменена на сервере. Сравните изменения перед повторной отправкой.",
                "current_version": task.version,
                "current_status": task.status,
                "current_planned_date": (
                    task.planned_date.isoformat() if task.planned_date else None
                ),
                "current_assigned_user_id": task.assigned_user_id,
            },
        )
