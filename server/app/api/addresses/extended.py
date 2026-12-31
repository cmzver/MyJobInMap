"""
API endpoints для расширенной карточки объекта.

Управление системами, оборудованием, документами, контактами.
"""

import os
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import Integer, cast, func, or_
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.models import (
    AddressAssigneeModel,
    AddressContactModel,
    AddressDocumentModel,
    AddressEquipmentModel,
    AddressHistoryEventType,
    AddressHistoryModel,
    AddressModel,
    AddressSystemModel,
    IntercomPanelModel,
    TaskModel,
    TaskStatus,
    get_db,
)
from app.models.user import UserModel
from app.schemas.address import (
    AddressAssigneeCreate,
    AddressAssigneeResponse,
    AddressContactCreate,
    AddressContactResponse,
    AddressContactUpdate,
    AddressDocumentResponse,
    AddressEquipmentCreate,
    AddressEquipmentResponse,
    AddressEquipmentUpdate,
    AddressFullResponse,
    AddressHistoryResponse,
    AddressSystemCreate,
    AddressSystemResponse,
    AddressSystemUpdate,
    IntercomPanelCreate,
    IntercomPanelResponse,
    IntercomPanelUpdate,
    TaskStats,
)
from app.schemas.datetime_utc import iso_utc
from app.services.auth import (
    get_current_dispatcher_or_admin,
    get_current_user_required,
)
from app.services.tenant_filter import TenantFilter
from app.services.user_group_service import resolve_role_label
from app.utils import normalize_priority_value

router = APIRouter(prefix="/api/addresses", tags=["Address Extended"])

# Директория для документов
DOCUMENTS_DIR = os.path.join(settings.BASE_DIR, "uploads", "address_documents")
os.makedirs(DOCUMENTS_DIR, exist_ok=True)


def get_address_or_404(
    address_id: int, db: Session, user: Optional[UserModel] = None
) -> AddressModel:
    """Получить адрес или 404"""
    address = db.query(AddressModel).filter(AddressModel.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Адрес не найден")
    if user is not None:
        TenantFilter(user).enforce_access(address, detail="Нет доступа к этому адресу")
    return address


def detach_tasks_from_systems(db: Session, system_ids) -> None:
    """Отвязать заявки от удаляемых систем объекта.

    tasks.system_id ссылается на address_systems без ON DELETE: удаление
    системы (или всего объекта), по которой были заявки, падало на внешнем
    ключе (500). Тип системы остаётся в заявке строкой (system_type).
    """
    ids = list(system_ids)
    if ids:
        db.query(TaskModel).filter(TaskModel.system_id.in_(ids)).update(
            {TaskModel.system_id: None}, synchronize_session=False
        )


def add_history_event(
    db: Session,
    address_id: int,
    event_type: AddressHistoryEventType,
    description: str,
    user_id: Optional[int] = None,
):
    """Добавить запись в историю объекта"""
    history = AddressHistoryModel(
        address_id=address_id,
        event_type=event_type.value,
        description=description,
        user_id=user_id,
    )
    db.add(history)


def build_task_filters_for_address(address: AddressModel):
    """Заявки дома — привязанные к нему (tasks.address_id).

    Раньше сюда подмешивались совпадения по подстрокам адреса, и к дому «1»
    цеплялись заявки «11/1». Привязку делает TaskService: при создании
    заявки, при заведении дома и его правке (link_tasks_to_address), для
    старых данных — scripts/link_tasks_to_addresses.py.
    """
    return [TaskModel.address_id == address.id]


# ============================================
# Full Address Card
# ============================================


@router.get("/{address_id}/full", response_model=AddressFullResponse)
def get_address_full(
    address_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить полную карточку объекта со всеми связанными данными"""
    address = get_address_or_404(address_id, db, user)
    tenant = TenantFilter(user)

    # Получаем статистику заявок по этому адресу
    task_filters = build_task_filters_for_address(address)
    task_stats_query = tenant.apply(
        db.query(
            func.count(TaskModel.id).label("total"),
            func.sum(cast(TaskModel.status == TaskStatus.NEW.value, Integer)).label(
                "new"
            ),
            func.sum(
                cast(TaskModel.status == TaskStatus.IN_PROGRESS.value, Integer)
            ).label("in_progress"),
            func.sum(cast(TaskModel.status == TaskStatus.DONE.value, Integer)).label(
                "done"
            ),
            func.sum(
                cast(TaskModel.status == TaskStatus.CANCELLED.value, Integer)
            ).label("cancelled"),
        ),
        TaskModel,
    )

    if task_filters:
        task_stats_query = task_stats_query.filter(or_(*task_filters))

    task_stats_query = task_stats_query.first()

    task_stats = TaskStats(
        total=task_stats_query.total or 0,
        new=task_stats_query.new or 0,
        in_progress=task_stats_query.in_progress or 0,
        done=task_stats_query.done or 0,
        cancelled=task_stats_query.cancelled or 0,
    )

    # Формируем ответ с документами (добавляем имя создателя)
    documents = []
    for doc in address.documents:
        doc_dict = {
            "id": doc.id,
            "address_id": doc.address_id,
            "name": doc.name,
            "doc_type": doc.doc_type,
            "file_path": doc.file_path,
            "file_size": doc.file_size,
            "mime_type": doc.mime_type,
            "valid_from": doc.valid_from,
            "valid_until": doc.valid_until,
            "notes": doc.notes,
            "created_at": doc.created_at,
            "created_by_id": doc.created_by_id,
            "created_by_name": doc.created_by.full_name if doc.created_by else None,
        }
        documents.append(AddressDocumentResponse(**doc_dict))

    return AddressFullResponse(
        id=address.id,
        address=address.address,
        city=address.city,
        street=address.street,
        building=address.building,
        corpus=address.corpus,
        entrance=address.entrance,
        lat=address.lat,
        lon=address.lon,
        district=address.district,
        fias_id=address.fias_id,
        entrance_count=address.entrance_count,
        floor_count=address.floor_count,
        apartment_count=address.apartment_count,
        has_elevator=address.has_elevator,
        has_intercom=address.has_intercom,
        intercom_code=address.intercom_code,
        management_company=address.management_company,
        management_phone=address.management_phone,
        counterparty_id=address.counterparty_id,
        notes=address.notes,
        extra_info=address.extra_info,
        is_active=address.is_active,
        created_at=address.created_at,
        updated_at=address.updated_at,
        systems=[AddressSystemResponse.model_validate(s) for s in address.systems],
        equipment=[
            AddressEquipmentResponse.model_validate(e) for e in address.equipment
        ],
        panels=[IntercomPanelResponse.model_validate(p) for p in address.panels],
        documents=documents,
        contacts=[AddressContactResponse.model_validate(c) for c in address.contacts],
        task_stats=task_stats,
    )


# ============================================
# Systems CRUD
# ============================================


@router.get("/{address_id}/systems", response_model=list[AddressSystemResponse])
def get_address_systems(
    address_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить системы объекта"""
    get_address_or_404(address_id, db, user)
    systems = (
        db.query(AddressSystemModel)
        .filter(AddressSystemModel.address_id == address_id)
        .order_by(AddressSystemModel.name)
        .all()
    )
    return [AddressSystemResponse.model_validate(s) for s in systems]


@router.post(
    "/{address_id}/systems", response_model=AddressSystemResponse, status_code=201
)
def create_address_system(
    address_id: int,
    data: AddressSystemCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Добавить систему на объект"""
    get_address_or_404(address_id, db, user)

    system = AddressSystemModel(address_id=address_id, **data.model_dump())
    db.add(system)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.SYSTEM_ADDED,
        f"Добавлена система: {data.name}",
        user.id,
    )

    db.commit()
    db.refresh(system)
    return AddressSystemResponse.model_validate(system)


@router.patch("/{address_id}/systems/{system_id}", response_model=AddressSystemResponse)
def update_address_system(
    address_id: int,
    system_id: int,
    data: AddressSystemUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Обновить систему"""
    get_address_or_404(address_id, db, user)
    system = (
        db.query(AddressSystemModel)
        .filter(
            AddressSystemModel.id == system_id,
            AddressSystemModel.address_id == address_id,
        )
        .first()
    )

    if not system:
        raise HTTPException(status_code=404, detail="Система не найдена")

    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(system, key, value)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.SYSTEM_UPDATED,
        f"Обновлена система: {system.name}",
        user.id,
    )

    db.commit()
    db.refresh(system)
    return AddressSystemResponse.model_validate(system)


@router.delete("/{address_id}/systems/{system_id}", status_code=204)
def delete_address_system(
    address_id: int,
    system_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Удалить систему"""
    get_address_or_404(address_id, db, user)
    system = (
        db.query(AddressSystemModel)
        .filter(
            AddressSystemModel.id == system_id,
            AddressSystemModel.address_id == address_id,
        )
        .first()
    )

    if not system:
        raise HTTPException(status_code=404, detail="Система не найдена")

    system_name = system.name
    detach_tasks_from_systems(db, [system.id])
    db.delete(system)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.SYSTEM_UPDATED,
        f"Удалена система: {system_name}",
        user.id,
    )

    db.commit()


# ============================================
# Equipment CRUD
# ============================================


@router.get("/{address_id}/equipment", response_model=list[AddressEquipmentResponse])
def get_address_equipment(
    address_id: int,
    system_id: Optional[int] = Query(None, description="Фильтр по системе"),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить оборудование объекта"""
    get_address_or_404(address_id, db, user)

    query = db.query(AddressEquipmentModel).filter(
        AddressEquipmentModel.address_id == address_id
    )

    if system_id is not None:
        query = query.filter(AddressEquipmentModel.system_id == system_id)

    equipment = query.order_by(AddressEquipmentModel.name).all()
    return [AddressEquipmentResponse.model_validate(e) for e in equipment]


@router.post(
    "/{address_id}/equipment", response_model=AddressEquipmentResponse, status_code=201
)
def create_address_equipment(
    address_id: int,
    data: AddressEquipmentCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Добавить оборудование на объект"""
    get_address_or_404(address_id, db, user)

    # Проверяем существование системы если указана
    if data.system_id:
        system = (
            db.query(AddressSystemModel)
            .filter(
                AddressSystemModel.id == data.system_id,
                AddressSystemModel.address_id == address_id,
            )
            .first()
        )
        if not system:
            raise HTTPException(
                status_code=400, detail="Система не найдена на этом объекте"
            )

    equipment = AddressEquipmentModel(address_id=address_id, **data.model_dump())
    db.add(equipment)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.EQUIPMENT_ADDED,
        f"Добавлено оборудование: {data.name} (кол-во: {data.quantity})",
        user.id,
    )

    db.commit()
    db.refresh(equipment)
    return AddressEquipmentResponse.model_validate(equipment)


@router.patch(
    "/{address_id}/equipment/{equipment_id}", response_model=AddressEquipmentResponse
)
def update_address_equipment(
    address_id: int,
    equipment_id: int,
    data: AddressEquipmentUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Обновить оборудование"""
    get_address_or_404(address_id, db, user)
    equipment = (
        db.query(AddressEquipmentModel)
        .filter(
            AddressEquipmentModel.id == equipment_id,
            AddressEquipmentModel.address_id == address_id,
        )
        .first()
    )

    if not equipment:
        raise HTTPException(status_code=404, detail="Оборудование не найдено")

    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(equipment, key, value)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.EQUIPMENT_UPDATED,
        f"Обновлено оборудование: {equipment.name}",
        user.id,
    )

    db.commit()
    db.refresh(equipment)
    return AddressEquipmentResponse.model_validate(equipment)


@router.delete("/{address_id}/equipment/{equipment_id}", status_code=204)
def delete_address_equipment(
    address_id: int,
    equipment_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Удалить оборудование"""
    get_address_or_404(address_id, db, user)
    equipment = (
        db.query(AddressEquipmentModel)
        .filter(
            AddressEquipmentModel.id == equipment_id,
            AddressEquipmentModel.address_id == address_id,
        )
        .first()
    )

    if not equipment:
        raise HTTPException(status_code=404, detail="Оборудование не найдено")

    equipment_name = equipment.name
    db.delete(equipment)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.EQUIPMENT_UPDATED,
        f"Удалено оборудование: {equipment_name}",
        user.id,
    )

    db.commit()


# ============================================
# Intercom Panels CRUD
# ============================================


@router.get("/{address_id}/panels", response_model=list[IntercomPanelResponse])
def get_address_panels(
    address_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить сетевые панели объекта"""
    get_address_or_404(address_id, db, user)
    panels = (
        db.query(IntercomPanelModel)
        .filter(IntercomPanelModel.address_id == address_id)
        .order_by(IntercomPanelModel.entrance, IntercomPanelModel.id)
        .all()
    )
    return [IntercomPanelResponse.model_validate(p) for p in panels]


@router.post(
    "/{address_id}/panels", response_model=IntercomPanelResponse, status_code=201
)
def create_address_panel(
    address_id: int,
    data: IntercomPanelCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Добавить сетевую панель на объект"""
    get_address_or_404(address_id, db, user)

    panel = IntercomPanelModel(address_id=address_id, **data.model_dump())
    db.add(panel)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.PANEL_ADDED,
        f"Добавлена панель: {data.label or data.ip}",
        user.id,
    )

    db.commit()
    db.refresh(panel)
    return IntercomPanelResponse.model_validate(panel)


@router.patch("/{address_id}/panels/{panel_id}", response_model=IntercomPanelResponse)
def update_address_panel(
    address_id: int,
    panel_id: int,
    data: IntercomPanelUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Обновить сетевую панель"""
    get_address_or_404(address_id, db, user)
    panel = (
        db.query(IntercomPanelModel)
        .filter(
            IntercomPanelModel.id == panel_id,
            IntercomPanelModel.address_id == address_id,
        )
        .first()
    )

    if not panel:
        raise HTTPException(status_code=404, detail="Панель не найдена")

    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(panel, key, value)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.PANEL_UPDATED,
        f"Обновлена панель: {panel.label or panel.ip}",
        user.id,
    )

    db.commit()
    db.refresh(panel)
    return IntercomPanelResponse.model_validate(panel)


@router.delete("/{address_id}/panels/{panel_id}", status_code=204)
def delete_address_panel(
    address_id: int,
    panel_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Удалить сетевую панель"""
    get_address_or_404(address_id, db, user)
    panel = (
        db.query(IntercomPanelModel)
        .filter(
            IntercomPanelModel.id == panel_id,
            IntercomPanelModel.address_id == address_id,
        )
        .first()
    )

    if not panel:
        raise HTTPException(status_code=404, detail="Панель не найдена")

    panel_name = panel.label or panel.ip
    db.delete(panel)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.PANEL_UPDATED,
        f"Удалена панель: {panel_name}",
        user.id,
    )

    db.commit()


# ============================================
# Assignees (per-user access) CRUD — admin/dispatcher only
# ============================================


def _assignee_to_response(
    db: Session, assignee: AddressAssigneeModel
) -> AddressAssigneeResponse:
    """Собрать ответ о привязке с данными пользователя."""
    u = assignee.user
    role_label = None
    if u is not None:
        role_label = resolve_role_label(db, u.role, u.organization_id)
    return AddressAssigneeResponse(
        id=assignee.id,
        address_id=assignee.address_id,
        user_id=assignee.user_id,
        full_name=u.full_name if u else None,
        username=u.username if u else None,
        role_label=role_label,
        created_at=assignee.created_at,
        created_by_name=(
            assignee.created_by.full_name if assignee.created_by else None
        ),
    )


@router.get("/{address_id}/assignees", response_model=list[AddressAssigneeResponse])
def get_address_assignees(
    address_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Список ответственных за адрес (только admin/dispatcher)."""
    get_address_or_404(address_id, db, user)
    assignees = (
        db.query(AddressAssigneeModel)
        .options(
            joinedload(AddressAssigneeModel.user),
            joinedload(AddressAssigneeModel.created_by),
        )
        .filter(AddressAssigneeModel.address_id == address_id)
        .order_by(AddressAssigneeModel.created_at)
        .all()
    )
    return [_assignee_to_response(db, a) for a in assignees]


@router.post(
    "/{address_id}/assignees",
    response_model=AddressAssigneeResponse,
    status_code=201,
)
def add_address_assignee(
    address_id: int,
    data: AddressAssigneeCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Назначить пользователя на адрес (только admin/dispatcher)."""
    get_address_or_404(address_id, db, user)

    target = db.query(UserModel).filter(UserModel.id == data.user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    # Назначаемый должен быть из той же организации.
    TenantFilter(user).enforce_access(
        target, detail="Пользователь из другой организации"
    )

    existing = (
        db.query(AddressAssigneeModel)
        .filter(
            AddressAssigneeModel.address_id == address_id,
            AddressAssigneeModel.user_id == data.user_id,
        )
        .first()
    )
    if existing:
        return _assignee_to_response(db, existing)

    assignee = AddressAssigneeModel(
        address_id=address_id,
        user_id=data.user_id,
        created_by_id=user.id,
    )
    db.add(assignee)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.ASSIGNEE_ADDED,
        f"Назначен ответственный: {target.full_name or target.username}",
        user.id,
    )

    db.commit()
    db.refresh(assignee)
    return _assignee_to_response(db, assignee)


@router.delete("/{address_id}/assignees/{user_id}", status_code=204)
def remove_address_assignee(
    address_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Снять пользователя с адреса (только admin/dispatcher)."""
    get_address_or_404(address_id, db, user)
    assignee = (
        db.query(AddressAssigneeModel)
        .filter(
            AddressAssigneeModel.address_id == address_id,
            AddressAssigneeModel.user_id == user_id,
        )
        .first()
    )
    if not assignee:
        raise HTTPException(status_code=404, detail="Привязка не найдена")

    target_name = (
        assignee.user.full_name or assignee.user.username
        if assignee.user
        else str(user_id)
    )
    db.delete(assignee)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.ASSIGNEE_REMOVED,
        f"Снят ответственный: {target_name}",
        user.id,
    )

    db.commit()


# ============================================
# Documents CRUD
# ============================================


@router.get("/{address_id}/documents", response_model=list[AddressDocumentResponse])
def get_address_documents(
    address_id: int,
    doc_type: Optional[str] = Query(None, description="Фильтр по типу"),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить документы объекта"""
    get_address_or_404(address_id, db, user)

    query = (
        db.query(AddressDocumentModel)
        .options(joinedload(AddressDocumentModel.created_by))
        .filter(AddressDocumentModel.address_id == address_id)
    )

    if doc_type:
        query = query.filter(AddressDocumentModel.doc_type == doc_type)

    documents = query.order_by(AddressDocumentModel.created_at.desc()).all()

    result = []
    for doc in documents:
        result.append(
            AddressDocumentResponse(
                id=doc.id,
                address_id=doc.address_id,
                name=doc.name,
                doc_type=doc.doc_type,
                file_path=doc.file_path,
                file_size=doc.file_size,
                mime_type=doc.mime_type,
                valid_from=doc.valid_from,
                valid_until=doc.valid_until,
                notes=doc.notes,
                created_at=doc.created_at,
                created_by_id=doc.created_by_id,
                created_by_name=doc.created_by.full_name if doc.created_by else None,
            )
        )

    return result


@router.post(
    "/{address_id}/documents", response_model=AddressDocumentResponse, status_code=201
)
def upload_address_document(
    address_id: int,
    file: UploadFile = File(...),
    name: str = Form(...),
    doc_type: str = Form(default="other"),
    valid_from: Optional[str] = Form(default=None),
    valid_until: Optional[str] = Form(default=None),
    notes: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Загрузить документ на объект"""
    get_address_or_404(address_id, db, user)

    from app.utils.uploads import (
        MAX_DOCUMENT_BYTES,
        read_bounded,
        validate_document_upload,
    )

    content = read_bounded(file, MAX_DOCUMENT_BYTES, label="Документ")
    file_ext, safe_mime = validate_document_upload(file.filename, content)

    # Создаём директорию для адреса
    address_dir = os.path.join(DOCUMENTS_DIR, str(address_id))
    os.makedirs(address_dir, exist_ok=True)

    # Генерируем уникальное имя файла
    unique_filename = f"{uuid.uuid4()}{file_ext}"
    file_path = os.path.join(address_dir, unique_filename)

    # Сохраняем файл
    with open(file_path, "wb") as f:
        f.write(content)

    # Парсим даты
    parsed_valid_from = None
    parsed_valid_until = None
    if valid_from:
        try:
            parsed_valid_from = datetime.fromisoformat(
                valid_from.replace("Z", "+00:00")
            )
        except ValueError:
            pass
    if valid_until:
        try:
            parsed_valid_until = datetime.fromisoformat(
                valid_until.replace("Z", "+00:00")
            )
        except ValueError:
            pass

    # Создаём запись в БД
    document = AddressDocumentModel(
        address_id=address_id,
        name=name,
        doc_type=doc_type,
        file_path=f"/uploads/address_documents/{address_id}/{unique_filename}",
        file_size=len(content),
        mime_type=safe_mime,
        valid_from=parsed_valid_from,
        valid_until=parsed_valid_until,
        notes=notes,
        created_by_id=user.id,
    )
    db.add(document)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.DOCUMENT_ADDED,
        f"Добавлен документ: {name}",
        user.id,
    )

    db.commit()
    db.refresh(document)

    return AddressDocumentResponse(
        id=document.id,
        address_id=document.address_id,
        name=document.name,
        doc_type=document.doc_type,
        file_path=document.file_path,
        file_size=document.file_size,
        mime_type=document.mime_type,
        valid_from=document.valid_from,
        valid_until=document.valid_until,
        notes=document.notes,
        created_at=document.created_at,
        created_by_id=document.created_by_id,
        created_by_name=user.full_name,
    )


@router.get("/{address_id}/documents/{document_id}/download")
def download_address_document(
    address_id: int,
    document_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Скачать документ"""
    get_address_or_404(address_id, db, user)
    document = (
        db.query(AddressDocumentModel)
        .filter(
            AddressDocumentModel.id == document_id,
            AddressDocumentModel.address_id == address_id,
        )
        .first()
    )

    if not document:
        raise HTTPException(status_code=404, detail="Документ не найден")

    from app.utils.uploads import is_within_directory

    # Формируем путь к файлу с защитой от path traversal
    file_path = os.path.join(settings.BASE_DIR, document.file_path.lstrip("/"))
    resolved = os.path.realpath(file_path)
    if not is_within_directory(DOCUMENTS_DIR, resolved):
        raise HTTPException(status_code=400, detail="Недопустимый путь к файлу")

    if not os.path.exists(resolved):
        raise HTTPException(status_code=404, detail="Файл не найден")

    return FileResponse(resolved, filename=document.name, media_type=document.mime_type)


@router.delete("/{address_id}/documents/{document_id}", status_code=204)
def delete_address_document(
    address_id: int,
    document_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Удалить документ"""
    get_address_or_404(address_id, db, user)
    document = (
        db.query(AddressDocumentModel)
        .filter(
            AddressDocumentModel.id == document_id,
            AddressDocumentModel.address_id == address_id,
        )
        .first()
    )

    if not document:
        raise HTTPException(status_code=404, detail="Документ не найден")

    from app.utils.uploads import is_within_directory

    # Удаляем файл с защитой от path traversal
    file_path = os.path.join(settings.BASE_DIR, document.file_path.lstrip("/"))
    resolved = os.path.realpath(file_path)
    if is_within_directory(DOCUMENTS_DIR, resolved) and os.path.exists(resolved):
        os.remove(resolved)

    document_name = document.name
    db.delete(document)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.DOCUMENT_REMOVED,
        f"Удалён документ: {document_name}",
        user.id,
    )

    db.commit()


# ============================================
# Contacts CRUD
# ============================================


@router.get("/{address_id}/contacts", response_model=list[AddressContactResponse])
def get_address_contacts(
    address_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить контакты объекта"""
    get_address_or_404(address_id, db, user)
    contacts = (
        db.query(AddressContactModel)
        .filter(AddressContactModel.address_id == address_id)
        .order_by(AddressContactModel.is_primary.desc(), AddressContactModel.name)
        .all()
    )
    return [AddressContactResponse.model_validate(c) for c in contacts]


@router.post(
    "/{address_id}/contacts", response_model=AddressContactResponse, status_code=201
)
def create_address_contact(
    address_id: int,
    data: AddressContactCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Добавить контакт на объект"""
    get_address_or_404(address_id, db, user)

    # Если новый контакт основной, сбрасываем флаг у других
    if data.is_primary:
        db.query(AddressContactModel).filter(
            AddressContactModel.address_id == address_id,
            AddressContactModel.is_primary == True,
        ).update({"is_primary": False})

    contact = AddressContactModel(address_id=address_id, **data.model_dump())
    db.add(contact)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.CONTACT_ADDED,
        f"Добавлен контакт: {data.name}",
        user.id,
    )

    db.commit()
    db.refresh(contact)
    return AddressContactResponse.model_validate(contact)


@router.patch(
    "/{address_id}/contacts/{contact_id}", response_model=AddressContactResponse
)
def update_address_contact(
    address_id: int,
    contact_id: int,
    data: AddressContactUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Обновить контакт"""
    get_address_or_404(address_id, db, user)
    contact = (
        db.query(AddressContactModel)
        .filter(
            AddressContactModel.id == contact_id,
            AddressContactModel.address_id == address_id,
        )
        .first()
    )

    if not contact:
        raise HTTPException(status_code=404, detail="Контакт не найден")

    # Если делаем контакт основным, сбрасываем у других
    if data.is_primary:
        db.query(AddressContactModel).filter(
            AddressContactModel.address_id == address_id,
            AddressContactModel.id != contact_id,
            AddressContactModel.is_primary == True,
        ).update({"is_primary": False})

    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(contact, key, value)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.CONTACT_UPDATED,
        f"Обновлён контакт: {contact.name}",
        user.id,
    )

    db.commit()
    db.refresh(contact)
    return AddressContactResponse.model_validate(contact)


@router.delete("/{address_id}/contacts/{contact_id}", status_code=204)
def delete_address_contact(
    address_id: int,
    contact_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_dispatcher_or_admin),
):
    """Удалить контакт"""
    get_address_or_404(address_id, db, user)
    contact = (
        db.query(AddressContactModel)
        .filter(
            AddressContactModel.id == contact_id,
            AddressContactModel.address_id == address_id,
        )
        .first()
    )

    if not contact:
        raise HTTPException(status_code=404, detail="Контакт не найден")

    contact_name = contact.name
    db.delete(contact)

    add_history_event(
        db,
        address_id,
        AddressHistoryEventType.CONTACT_UPDATED,
        f"Удалён контакт: {contact_name}",
        user.id,
    )

    db.commit()


# ============================================
# History
# ============================================


@router.get("/{address_id}/history", response_model=list[AddressHistoryResponse])
def get_address_history(
    address_id: int,
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить историю объекта"""
    get_address_or_404(address_id, db, user)

    history = (
        db.query(AddressHistoryModel)
        .filter(AddressHistoryModel.address_id == address_id)
        .order_by(AddressHistoryModel.created_at.desc())
        .limit(limit)
        .all()
    )

    result = []
    for h in history:
        result.append(
            AddressHistoryResponse(
                id=h.id,
                address_id=h.address_id,
                event_type=h.event_type,
                description=h.description,
                user_id=h.user_id,
                user_name=h.user.full_name if h.user else None,
                created_at=h.created_at,
            )
        )

    return result


# ============================================
# Tasks by Address
# ============================================


@router.get("/{address_id}/tasks")
def get_address_tasks(
    address_id: int,
    status: Optional[str] = Query(None, description="Фильтр по статусу"),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user_required),
):
    """Получить заявки по адресу"""
    address = get_address_or_404(address_id, db, user)
    tenant = TenantFilter(user)

    query = tenant.apply(db.query(TaskModel), TaskModel)

    filters = build_task_filters_for_address(address)
    if filters:
        query = query.filter(or_(*filters))

    if status:
        query = query.filter(TaskModel.status == status)

    tasks = query.order_by(TaskModel.created_at.desc()).limit(limit).all()

    return [
        {
            "id": t.id,
            "task_number": t.task_number,
            "title": t.title,
            "status": t.status,
            "priority": normalize_priority_value(t.priority, default="CURRENT"),
            "created_at": iso_utc(t.created_at),
            "assigned_user": t.assigned_user.full_name if t.assigned_user else None,
        }
        for t in tasks
    ]
