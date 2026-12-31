"""
Chat API Tests
==============
Тесты для REST API чата: разговоры, сообщения, реакции, прочтение.
"""

from pathlib import Path

import pytest

from app.config import settings

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def second_user(db_session):
    """Второй пользователь для direct-чата."""
    from app.models import UserModel, UserRole
    from app.services.auth import get_password_hash

    user = UserModel(
        username="user2",
        password_hash=get_password_hash("user2"),
        full_name="User Two",
        role=UserRole.WORKER.value,
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def second_user_token(client, second_user):
    """JWT-токен для второго пользователя."""
    response = client.post(
        "/api/auth/login",
        data={"username": "user2", "password": "user2"},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


@pytest.fixture
def second_auth_headers(second_user_token):
    return {"Authorization": f"Bearer {second_user_token}"}


@pytest.fixture
def sample_task(db_session, admin_user):
    """Тестовая заявка."""
    from app.models.task import TaskModel

    task = TaskModel(
        title="Test Task",
        raw_address="Test Address",
        description="Test desc",
        status="NEW",
        priority="CURRENT",
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)
    return task


# ============================================================================
# Conversations: CREATE
# ============================================================================


class TestCreateConversation:
    def test_create_direct_chat(self, client, auth_headers, second_user):
        """Создание direct-чата."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["type"] == "direct"

    def test_create_direct_idempotent(self, client, auth_headers, second_user):
        """Повторное создание direct-чата возвращает тот же."""
        resp1 = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        resp2 = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        assert resp1.json()["id"] == resp2.json()["id"]

    def test_create_group_chat(self, client, auth_headers, second_user):
        """Создание группового чата."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Test Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["type"] == "group"
        assert data["name"] == "Test Group"

    def test_create_group_requires_name(self, client, auth_headers):
        """Группа без имени — ошибка."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "member_user_ids": [],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_create_direct_requires_one_member(self, client, auth_headers):
        """Direct без собеседника — ошибка."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_create_direct_self_chat_forbidden(self, client, auth_headers, admin_user):
        """Нельзя создать чат с самим собой."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [admin_user.id],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_create_task_chat(self, client, auth_headers, sample_task):
        """Создание чата по заявке."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "task",
                "task_id": sample_task.id,
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["task_id"] == sample_task.id

    def test_create_task_chat_idempotent(self, client, auth_headers, sample_task):
        """Повторное создание чата по заявке — тот же."""
        resp1 = client.post(
            "/api/chat/conversations",
            json={
                "type": "task",
                "task_id": sample_task.id,
            },
            headers=auth_headers,
        )
        resp2 = client.post(
            "/api/chat/conversations",
            json={
                "type": "task",
                "task_id": sample_task.id,
            },
            headers=auth_headers,
        )
        assert resp1.json()["id"] == resp2.json()["id"]

    def test_unauthenticated_rejected(self, client):
        """Без токена — 401."""
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [999],
            },
        )
        assert resp.status_code in (401, 403)


# ============================================================================
# Conversations: LIST / GET
# ============================================================================


class TestListConversations:
    def test_list_empty(self, client, auth_headers):
        """Пустой список чатов."""
        resp = client.get("/api/chat/conversations", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json() == []

    def test_list_after_create(self, client, auth_headers, second_user):
        """Чат появляется в списке после создания."""
        client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )

        resp = client.get("/api/chat/conversations", headers=auth_headers)
        assert resp.status_code == 200
        items = resp.json()
        assert len(items) == 1
        assert items[0]["type"] == "direct"

    def test_get_conversation_detail(self, client, auth_headers, second_user):
        """Детали чата включают участников."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        resp = client.get(f"/api/chat/conversations/{conv_id}", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["members"]) == 2

    def test_get_nonexistent_conversation(self, client, auth_headers):
        """Несуществующий чат — 404."""
        resp = client.get("/api/chat/conversations/99999", headers=auth_headers)
        assert resp.status_code in (403, 404)

    def test_non_member_cannot_view(
        self, client, auth_headers, second_user, second_auth_headers, worker_user
    ):
        """Неучастник не видит чат."""
        from app.models import UserModel
        from app.services.auth import get_password_hash

        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        # Worker не участник
        worker_resp = client.post(
            "/api/auth/login",
            data={"username": "worker", "password": "worker"},
        )
        if worker_resp.status_code == 200:
            worker_headers = {
                "Authorization": f"Bearer {worker_resp.json()['access_token']}"
            }
            resp = client.get(
                f"/api/chat/conversations/{conv_id}", headers=worker_headers
            )
            assert resp.status_code == 403


# ============================================================================
# Conversations: UPDATE / MEMBERS
# ============================================================================


class TestConversationManagement:
    def test_update_group_name(self, client, auth_headers, second_user):
        """Переименование группового чата."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Old Name",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        resp = client.patch(
            f"/api/chat/conversations/{conv_id}",
            json={
                "name": "New Name",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "New Name"

        messages_resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages",
            headers=auth_headers,
        )
        assert messages_resp.status_code == 200
        items = messages_resp.json()["items"]
        assert any(
            item["message_type"] == "system"
            and item["text"] == 'переименовал(а) чат в "New Name"'
            for item in items
        )

    def test_role_and_owner_system_messages_are_in_russian(
        self, client, auth_headers, second_user
    ):
        """В ленте — «администратор»/«права владельца», а не admin/ownership."""
        conv_id = client.post(
            "/api/chat/conversations",
            json={"type": "group", "name": "G", "member_user_ids": [second_user.id]},
            headers=auth_headers,
        ).json()["id"]
        client.patch(
            f"/api/chat/conversations/{conv_id}/members/{second_user.id}",
            json={"role": "admin"},
            headers=auth_headers,
        )
        client.post(
            f"/api/chat/conversations/{conv_id}/transfer-ownership",
            json={"user_id": second_user.id},
            headers=auth_headers,
        )
        texts = [
            item["text"]
            for item in client.get(
                f"/api/chat/conversations/{conv_id}/messages", headers=auth_headers
            ).json()["items"]
            if item["message_type"] == "system"
        ]
        assert any(t.endswith("на «администратор»") for t in texts)
        assert any(
            t.startswith("передал(а) права владельца пользователю") for t in texts
        )
        assert not any("ownership" in t or t.endswith(" admin") for t in texts)

    def test_cannot_rename_direct(self, client, auth_headers, second_user):
        """Нельзя переименовать direct-чат."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        resp = client.patch(
            f"/api/chat/conversations/{conv_id}",
            json={
                "name": "Bad",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_add_members(
        self, client, auth_headers, second_user, worker_user, db_session
    ):
        """Добавление участника в групповой чат."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/members",
            json={
                "user_ids": [worker_user.id],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        member_ids = [m["user_id"] for m in resp.json()]
        assert worker_user.id in member_ids

    def test_remove_member(self, client, auth_headers, second_user):
        """Удаление участника из группового чата (owner удаляет member)."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        resp = client.delete(
            f"/api/chat/conversations/{conv_id}/members/{second_user.id}",
            headers=auth_headers,
        )
        assert resp.status_code == 200

    def test_mute_conversation(self, client, auth_headers, second_user):
        """Mute чата."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        resp = client.patch(
            f"/api/chat/conversations/{conv_id}/mute",
            json={
                "is_muted": True,
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200

    def test_archive_conversation(self, client, auth_headers, second_user):
        """Archive чата — не показывается в списке."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        client.patch(
            f"/api/chat/conversations/{conv_id}/archive",
            json={
                "is_archived": True,
            },
            headers=auth_headers,
        )

        resp = client.get("/api/chat/conversations", headers=auth_headers)
        assert len(resp.json()) == 0

        # С include_archived — показывается
        resp = client.get(
            "/api/chat/conversations?include_archived=true", headers=auth_headers
        )
        assert len(resp.json()) == 1

    def test_upload_group_avatar(
        self, client, auth_headers, second_user, tmp_path, monkeypatch
    ):
        """Owner может загрузить аватар группового чата."""
        monkeypatch.setattr(type(settings), "BASE_DIR", property(lambda self: tmp_path))

        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        valid_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/avatar",
            headers=auth_headers,
            files={"avatar": ("group.png", valid_png, "image/png")},
        )
        assert resp.status_code == 200

        data = resp.json()
        assert data["avatar_url"].startswith(
            f"/api/chat/conversations/{conv_id}/avatar/"
        )

        saved_name = Path(data["avatar_url"]).name
        saved_path = tmp_path / "uploads" / "chat_avatars" / str(conv_id) / saved_name
        assert saved_path.exists()

        file_resp = client.get(data["avatar_url"])
        assert file_resp.status_code == 200
        assert file_resp.content == valid_png


class TestConversationManagementWebSocket:
    @staticmethod
    def _mock_ws_auth(monkeypatch, token_map):
        monkeypatch.setattr(
            "app.api.websocket._authenticate_websocket_user",
            lambda token, db=None: token_map.get(token),
        )

    def test_ws_does_not_hold_db_transaction(
        self, client, auth_headers, second_user, db_session, monkeypatch
    ):
        """Открытый WebSocket не держит соединение пула: после входа, typing и
        отметки прочтения транзакция сессии завершена. Чужой чат в chat_read
        не рвёт соединение."""
        from app.services.auth import create_access_token

        conv_id = client.post(
            "/api/chat/conversations",
            json={"type": "direct", "member_user_ids": [second_user.id]},
            headers=auth_headers,
        ).json()["id"]
        token = create_access_token(
            {
                "sub": second_user.username,
                "user_id": second_user.id,
                "auth_version": second_user.auth_version,
            }
        )

        with client.websocket_connect(f"/ws?token={token}") as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            assert not db_session.in_transaction()

            ws.send_json({"type": "chat_typing", "conversation_id": conv_id})
            ws.send_json(
                {"type": "chat_read", "conversation_id": 999999, "last_message_id": 1}
            )
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            assert not db_session.in_transaction()

    def test_ws_receives_conversation_renamed(
        self, client, auth_headers, second_user, monkeypatch
    ):
        """Участник получает websocket event при переименовании группы."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Old Name",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        self._mock_ws_auth(
            monkeypatch, {"user2-token": (second_user.id, None, False, False)}
        )

        with client.websocket_connect("/ws?token=user2-token") as ws:
            resp = client.patch(
                f"/api/chat/conversations/{conv_id}",
                json={
                    "name": "Renamed Group",
                },
                headers=auth_headers,
            )

            assert resp.status_code == 200

            event = ws.receive_json()
            assert event["type"] == "chat_conversation_updated"
            assert event["data"]["conversation_id"] == conv_id
            assert event["data"]["action"] == "conversation_renamed"
            assert event["data"]["name"] == "Renamed Group"

    def test_ws_receives_member_added(
        self, client, auth_headers, second_user, worker_user, monkeypatch
    ):
        """Новый участник получает websocket event при добавлении в чат."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        self._mock_ws_auth(
            monkeypatch, {"worker-token": (worker_user.id, None, False, False)}
        )

        with client.websocket_connect("/ws?token=worker-token") as ws:
            resp = client.post(
                f"/api/chat/conversations/{conv_id}/members",
                json={
                    "user_ids": [worker_user.id],
                },
                headers=auth_headers,
            )

            assert resp.status_code == 200

            event = ws.receive_json()
            assert event["type"] == "chat_conversation_updated"
            assert event["data"]["conversation_id"] == conv_id
            assert event["data"]["action"] == "member_added"
            assert event["data"]["target_user_id"] == worker_user.id

    def test_ws_receives_member_role_updated(
        self, client, auth_headers, second_user, monkeypatch
    ):
        """Участник получает websocket event при смене роли."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        self._mock_ws_auth(
            monkeypatch, {"user2-token": (second_user.id, None, False, False)}
        )

        with client.websocket_connect("/ws?token=user2-token") as ws:
            resp = client.patch(
                f"/api/chat/conversations/{conv_id}/members/{second_user.id}",
                json={
                    "role": "admin",
                },
                headers=auth_headers,
            )

            assert resp.status_code == 200

            event = ws.receive_json()
            assert event["type"] == "chat_conversation_updated"
            assert event["data"]["conversation_id"] == conv_id
            assert event["data"]["action"] == "member_role_updated"
            assert event["data"]["target_user_id"] == second_user.id
            assert event["data"]["role"] == "admin"

    def test_ws_receives_ownership_transferred(
        self, client, auth_headers, second_user, monkeypatch
    ):
        """Участник получает websocket event при передаче ownership."""
        create_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Group",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = create_resp.json()["id"]

        self._mock_ws_auth(
            monkeypatch, {"user2-token": (second_user.id, None, False, False)}
        )

        with client.websocket_connect("/ws?token=user2-token") as ws:
            resp = client.post(
                f"/api/chat/conversations/{conv_id}/transfer-ownership",
                json={
                    "user_id": second_user.id,
                },
                headers=auth_headers,
            )

            assert resp.status_code == 200

            event = ws.receive_json()
            assert event["type"] == "chat_conversation_updated"
            assert event["data"]["conversation_id"] == conv_id
            assert event["data"]["action"] == "ownership_transferred"
            assert event["data"]["target_user_id"] == second_user.id
            assert event["data"]["role"] == "owner"


# ============================================================================
# Messages: SEND / GET
# ============================================================================


class TestMessages:
    def _create_direct(self, client, auth_headers, second_user):
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        return resp.json()["id"]

    def test_send_message(self, client, auth_headers, second_user):
        """Отправка текстового сообщения."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Hello!",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["text"] == "Hello!"
        assert data["message_type"] == "text"

    def test_send_empty_text_rejected(self, client, auth_headers, second_user):
        """Пустое текстовое сообщение — ошибка."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": None,
            },
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_get_messages(self, client, auth_headers, second_user):
        """Получение сообщений."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        # Отправить 3 сообщения
        for i in range(3):
            client.post(
                f"/api/chat/conversations/{conv_id}/messages",
                json={
                    "text": f"Message {i}",
                },
                headers=auth_headers,
            )

        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages", headers=auth_headers
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 3
        assert data["has_more"] is False

    def test_messages_cursor_pagination(self, client, auth_headers, second_user):
        """Cursor-пагинация сообщений."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        msg_ids = []
        for i in range(5):
            resp = client.post(
                f"/api/chat/conversations/{conv_id}/messages",
                json={
                    "text": f"Message {i}",
                },
                headers=auth_headers,
            )
            msg_ids.append(resp.json()["id"])

        # Первая страница (limit=2)
        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages?limit=2",
            headers=auth_headers,
        )
        data = resp.json()
        assert len(data["items"]) == 2
        assert data["has_more"] is True

        # Вторая страница
        before = data["items"][0]["id"]
        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages?limit=2&before_id={before}",
            headers=auth_headers,
        )
        data = resp.json()
        assert len(data["items"]) == 2
        assert data["has_more"] is True

    def test_messages_after_id_catchup(self, client, auth_headers, second_user):
        """after_id: catch-up возвращает только сообщения новее курсора (по возр.)."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        msg_ids = []
        for i in range(5):
            resp = client.post(
                f"/api/chat/conversations/{conv_id}/messages",
                json={"text": f"Message {i}"},
                headers=auth_headers,
            )
            msg_ids.append(resp.json()["id"])

        # Курсор — третье сообщение: ждём только два последних, по возрастанию.
        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages?after_id={msg_ids[2]}",
            headers=auth_headers,
        )
        data = resp.json()
        assert [m["id"] for m in data["items"]] == [msg_ids[3], msg_ids[4]]
        assert data["has_more"] is False

        # Пропущено больше limit → has_more=True (сигнал к полному рефетчу).
        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages?after_id={msg_ids[0]}&limit=2",
            headers=auth_headers,
        )
        data = resp.json()
        assert [m["id"] for m in data["items"]] == [msg_ids[1], msg_ids[2]]
        assert data["has_more"] is True

        # Курсор на последнем сообщении → пусто.
        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages?after_id={msg_ids[4]}",
            headers=auth_headers,
        )
        data = resp.json()
        assert data["items"] == []
        assert data["has_more"] is False

    def test_mention_creates_notification(
        self, client, auth_headers, db_session, second_user
    ):
        """@упоминание создаёт уведомление в колокольчик со ссылкой на чат."""
        from app.models import NotificationModel

        conv_id = self._create_direct(client, auth_headers, second_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"text": "@user2 глянь плиз"},
            headers=auth_headers,
        )
        assert resp.status_code == 200

        notif = (
            db_session.query(NotificationModel)
            .filter(
                NotificationModel.user_id == second_user.id,
                NotificationModel.conversation_id == conv_id,
            )
            .first()
        )
        assert notif is not None
        assert "Упоминание" in notif.title

    def test_task_status_change_posts_system_message(self, client, auth_headers):
        """Смена статуса заявки пишет системное сообщение в её чат."""
        task_id = client.post(
            "/api/tasks",
            json={"title": "Task", "address": "St, 1"},
            headers=auth_headers,
        ).json()["id"]

        # Открываем (создаём) чат заявки.
        conv_id = client.get(f"/api/chat/task/{task_id}", headers=auth_headers).json()[
            "id"
        ]

        resp = client.patch(
            f"/api/tasks/{task_id}/status",
            json={"status": "IN_PROGRESS"},
            headers=auth_headers,
        )
        assert resp.status_code == 200

        messages = client.get(
            f"/api/chat/conversations/{conv_id}/messages", headers=auth_headers
        ).json()["items"]
        system = [m for m in messages if m["message_type"] == "system"]
        assert len(system) == 1
        assert "Статус изменён" in system[0]["text"]

    def test_task_status_change_without_chat_ok(self, client, auth_headers):
        """Смена статуса без существующего чата заявки не падает."""
        task_id = client.post(
            "/api/tasks",
            json={"title": "Task", "address": "St, 2"},
            headers=auth_headers,
        ).json()["id"]

        resp = client.patch(
            f"/api/tasks/{task_id}/status",
            json={"status": "IN_PROGRESS"},
            headers=auth_headers,
        )
        assert resp.status_code == 200

    def test_reply_to_message(self, client, auth_headers, second_user):
        """Ответ на сообщение."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        msg_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Original",
            },
            headers=auth_headers,
        )
        msg_id = msg_resp.json()["id"]

        reply_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Reply",
                "reply_to_id": msg_id,
            },
            headers=auth_headers,
        )
        assert reply_resp.status_code == 200
        data = reply_resp.json()
        assert data["reply_to"] is not None
        assert data["reply_to"]["id"] == msg_id

    def test_edit_message(self, client, auth_headers, second_user):
        """Редактирование сообщения."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        msg_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Original",
            },
            headers=auth_headers,
        )
        msg_id = msg_resp.json()["id"]

        edit_resp = client.patch(
            f"/api/chat/messages/{msg_id}",
            json={
                "text": "Edited",
            },
            headers=auth_headers,
        )
        assert edit_resp.status_code == 200
        data = edit_resp.json()
        assert data["text"] == "Edited"
        assert data["is_edited"] is True

    def test_edit_others_message_forbidden(
        self, client, auth_headers, second_user, second_auth_headers
    ):
        """Нельзя редактировать чужое сообщение."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        msg_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Original",
            },
            headers=auth_headers,
        )
        msg_id = msg_resp.json()["id"]

        edit_resp = client.patch(
            f"/api/chat/messages/{msg_id}",
            json={
                "text": "Hacked",
            },
            headers=second_auth_headers,
        )
        assert edit_resp.status_code == 403

    def test_delete_message(self, client, auth_headers, second_user):
        """Soft delete сообщения."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        msg_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Will be deleted",
            },
            headers=auth_headers,
        )
        msg_id = msg_resp.json()["id"]

        del_resp = client.delete(f"/api/chat/messages/{msg_id}", headers=auth_headers)
        assert del_resp.status_code == 200

        # Проверяем что сообщение помечено как deleted
        list_resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages",
            headers=auth_headers,
        )
        msgs = list_resp.json()["items"]
        deleted_msg = next(m for m in msgs if m["id"] == msg_id)
        assert deleted_msg["is_deleted"] is True
        assert deleted_msg["text"] is None

    def test_search_messages(self, client, auth_headers, second_user):
        """Поиск по сообщениям."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Hello world",
            },
            headers=auth_headers,
        )
        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Goodbye world",
            },
            headers=auth_headers,
        )
        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Nothing here",
            },
            headers=auth_headers,
        )

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages/search",
            json={
                "query": "world",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert len(resp.json()) == 2

        # Пустой запрос → пусто, без ошибки.
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages/search",
            json={"query": "   "},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json() == []

    def test_global_search_across_chats(self, client, auth_headers, second_user):
        """Глобальный поиск находит сообщения во всех чатах пользователя."""
        conv_a = self._create_direct(client, auth_headers, second_user)
        client.post(
            f"/api/chat/conversations/{conv_a}/messages",
            json={"text": "unicorn alpha"},
            headers=auth_headers,
        )
        # Второй чат (групповой) с тем же словом.
        group = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Team",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        ).json()
        client.post(
            f"/api/chat/conversations/{group['id']}/messages",
            json={"text": "unicorn beta"},
            headers=auth_headers,
        )

        resp = client.post(
            "/api/chat/messages/search",
            json={"query": "unicorn"},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        conv_ids = {m["conversation_id"] for m in resp.json()}
        assert conv_ids == {conv_a, group["id"]}

    def test_global_search_excludes_foreign_chats(
        self, client, auth_headers, db_session, second_user, worker_user
    ):
        """Глобальный поиск не выдаёт сообщения из чужих чатов."""
        from app.services import chat_service

        # Чат между second_user и worker_user — текущий пользователь не участник.
        conv = chat_service.create_conversation(
            db_session,
            conv_type="direct",
            creator_id=second_user.id,
            organization_id=None,
            member_user_ids=[worker_user.id],
        )
        chat_service.send_message(
            db_session, conv.id, second_user.id, text="secret zebra"
        )

        resp = client.post(
            "/api/chat/messages/search",
            json={"query": "zebra"},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json() == []

    def test_non_member_cannot_send(
        self, client, auth_headers, second_user, worker_user
    ):
        """Неучастник не может отправлять сообщения."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        worker_resp = client.post(
            "/api/auth/login",
            data={"username": "worker", "password": "worker"},
        )
        if worker_resp.status_code == 200:
            worker_headers = {
                "Authorization": f"Bearer {worker_resp.json()['access_token']}"
            }
            resp = client.post(
                f"/api/chat/conversations/{conv_id}/messages",
                json={
                    "text": "Hacked",
                },
                headers=worker_headers,
            )
            assert resp.status_code == 403


# ============================================================================
# Reactions
# ============================================================================


class TestReactions:
    def _setup(self, client, auth_headers, second_user):
        """Создать чат и отправить сообщение."""
        conv_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = conv_resp.json()["id"]

        msg_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "React to me",
            },
            headers=auth_headers,
        )
        return conv_id, msg_resp.json()["id"]

    def test_add_reaction(self, client, auth_headers, second_user):
        """Добавление реакции."""
        _, msg_id = self._setup(client, auth_headers, second_user)

        resp = client.post(
            f"/api/chat/messages/{msg_id}/reactions",
            json={
                "emoji": "👍",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["emoji"] == "👍"
        assert data[0]["count"] == 1

    def test_toggle_reaction_off(self, client, auth_headers, second_user):
        """Убрать реакцию повторным toggle."""
        _, msg_id = self._setup(client, auth_headers, second_user)

        client.post(
            f"/api/chat/messages/{msg_id}/reactions",
            json={
                "emoji": "👍",
            },
            headers=auth_headers,
        )

        resp = client.post(
            f"/api/chat/messages/{msg_id}/reactions",
            json={
                "emoji": "👍",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert len(resp.json()) == 0

    def test_multiple_reactions(
        self, client, auth_headers, second_user, second_auth_headers
    ):
        """Несколько пользователей реагируют."""
        _, msg_id = self._setup(client, auth_headers, second_user)

        client.post(
            f"/api/chat/messages/{msg_id}/reactions",
            json={
                "emoji": "👍",
            },
            headers=auth_headers,
        )

        resp = client.post(
            f"/api/chat/messages/{msg_id}/reactions",
            json={
                "emoji": "👍",
            },
            headers=second_auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data[0]["count"] == 2


# ============================================================================
# Read Receipts
# ============================================================================


class TestReadReceipts:
    def test_mark_as_read(self, client, auth_headers, second_user):
        conv_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = conv_resp.json()["id"]

        msg_resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Read me",
            },
            headers=auth_headers,
        )
        msg_id = msg_resp.json()["id"]

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/read",
            json={
                "last_message_id": msg_id,
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200

    def test_unread_count(self, client, auth_headers, second_user, second_auth_headers):
        """Непрочитанные сообщения отображаются в списке."""
        conv_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = conv_resp.json()["id"]

        # Admin отправляет сообщение
        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Unread 1",
            },
            headers=auth_headers,
        )
        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": "Unread 2",
            },
            headers=auth_headers,
        )

        # Second user видит 2 непрочитанных
        resp = client.get("/api/chat/conversations", headers=second_auth_headers)
        items = resp.json()
        assert len(items) == 1
        assert items[0]["unread_count"] == 2


# ============================================================================
# Task Chat Shortcut
# ============================================================================


class TestTaskChat:
    def test_get_or_create_task_chat(self, client, auth_headers, sample_task):
        """Shortcut создаёт/возвращает чат заявки."""
        resp = client.get(f"/api/chat/task/{sample_task.id}", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["task_id"] == sample_task.id
        assert data["type"] == "task"

    def test_task_chat_idempotent(self, client, auth_headers, sample_task):
        """Повторный вызов — тот же чат."""
        resp1 = client.get(f"/api/chat/task/{sample_task.id}", headers=auth_headers)
        resp2 = client.get(f"/api/chat/task/{sample_task.id}", headers=auth_headers)
        assert resp1.json()["id"] == resp2.json()["id"]


# ============================================================================
# Mentions
# ============================================================================


class TestMentions:
    def test_mention_in_message(self, client, auth_headers, second_user, db_session):
        """@username создаёт mention."""
        conv_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = conv_resp.json()["id"]

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": f"Привет @{second_user.username}!",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["mentions"]) == 1
        assert data["mentions"][0]["username"] == second_user.username

    def test_mention_non_member_ignored(
        self, client, auth_headers, second_user, worker_user
    ):
        """@username неучастника чата — игнорируется."""
        conv_resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "direct",
                "member_user_ids": [second_user.id],
            },
            headers=auth_headers,
        )
        conv_id = conv_resp.json()["id"]

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={
                "text": f"Привет @{worker_user.username}!",
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["mentions"]) == 0


# ============================================================================
# Messages: ATTACHED TASK (прикреплённая заявка)
# ============================================================================


class TestTaskAttachment:
    def _create_direct(self, client, headers, other_user):
        resp = client.post(
            "/api/chat/conversations",
            json={"type": "direct", "member_user_ids": [other_user.id]},
            headers=headers,
        )
        return resp.json()["id"]

    def test_attach_task_sets_type_and_live_preview(
        self, client, auth_headers, second_user, sample_task
    ):
        """Сообщение с task_id → message_type=task и живое превью заявки."""
        conv_id = self._create_direct(client, auth_headers, second_user)

        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": sample_task.id},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["message_type"] == "task"
        assert data["attached_task"] is not None
        preview = data["attached_task"]
        assert preview["id"] == sample_task.id
        assert preview["title"] == sample_task.title
        assert preview["status"] == sample_task.status
        assert preview["accessible"] is True

    def test_attach_task_without_text_allowed(
        self, client, auth_headers, second_user, sample_task
    ):
        """Заявку можно прикрепить без текста (карточка-only)."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": sample_task.id, "text": None},
            headers=auth_headers,
        )
        assert resp.status_code == 200

    def test_attach_task_with_caption(
        self, client, auth_headers, second_user, sample_task
    ):
        """Подпись рядом с карточкой сохраняется."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": sample_task.id, "text": "Посмотри"},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["text"] == "Посмотри"
        assert data["attached_task"]["id"] == sample_task.id

    def test_attach_nonexistent_task_404(self, client, auth_headers, second_user):
        """Несуществующая заявка → 404, сообщение не создаётся."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": 999999},
            headers=auth_headers,
        )
        assert resp.status_code == 404

    def test_attach_task_forbidden_for_worker(
        self, client, second_auth_headers, second_user, admin_user, sample_task
    ):
        """Воркер не может прикрепить чужую (не назначенную ему) заявку → 403."""
        # second_user (worker) создаёт чат с админом
        conv_id = self._create_direct(client, second_auth_headers, admin_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": sample_task.id},
            headers=second_auth_headers,
        )
        assert resp.status_code in (403, 404)

    def test_deleted_task_preview_inaccessible(
        self, client, auth_headers, second_user, sample_task, db_session
    ):
        """Если заявку удалить после отправки — превью становится accessible=false."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": sample_task.id},
            headers=auth_headers,
        )
        # Удаляем заявку
        from app.models.task import TaskModel

        db_session.query(TaskModel).filter(TaskModel.id == sample_task.id).delete()
        db_session.commit()

        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages", headers=auth_headers
        )
        assert resp.status_code == 200
        msg = resp.json()["items"][0]
        assert msg["attached_task"] is not None
        assert msg["attached_task"]["accessible"] is False

    def test_conversation_snippet_for_task(
        self, client, auth_headers, second_user, sample_task
    ):
        """Сниппет последнего сообщения для заявки = '📋 Заявка...'."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        client.post(
            f"/api/chat/conversations/{conv_id}/messages",
            json={"task_id": sample_task.id},
            headers=auth_headers,
        )
        resp = client.get("/api/chat/conversations", headers=auth_headers)
        assert resp.status_code == 200
        conv = next(c for c in resp.json() if c["id"] == conv_id)
        assert conv["last_message"]["text"].startswith("📋 Заявка")


class TestSendMessageWithAttachment:
    """Атомарная отправка сообщения с вложением (без draft-сирот)."""

    def _create_direct(self, client, auth_headers, second_user):
        resp = client.post(
            "/api/chat/conversations",
            json={"type": "direct", "member_user_ids": [second_user.id]},
            headers=auth_headers,
        )
        return resp.json()["id"]

    def test_image_attachment_with_caption(self, client, auth_headers, second_user):
        """Картинка с подписью → message_type=image, одно вложение, текст сохранён."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        valid_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages/with-attachment",
            data={"text": "смотри"},
            files={"file": ("pic.png", valid_png, "image/png")},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["message_type"] == "image"
        assert data["text"] == "смотри"
        assert len(data["attachments"]) == 1
        assert data["attachments"][0]["file_name"] == "pic.png"

    def test_file_attachment_without_text(self, client, auth_headers, second_user):
        """Не-картинка без текста → message_type=file, текст None."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages/with-attachment",
            files={"file": ("doc.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["message_type"] == "file"
        assert data["text"] is None
        assert len(data["attachments"]) == 1

    def test_single_message_no_orphan(self, client, auth_headers, second_user):
        """В чате ровно одно сообщение с вложением — никакого пустого draft."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        valid_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        client.post(
            f"/api/chat/conversations/{conv_id}/messages/with-attachment",
            files={"file": ("a.png", valid_png, "image/png")},
            headers=auth_headers,
        )
        resp = client.get(
            f"/api/chat/conversations/{conv_id}/messages", headers=auth_headers
        )
        items = resp.json()["items"]
        assert len(items) == 1
        assert len(items[0]["attachments"]) == 1

    def test_reply_to_foreign_message_404(self, client, auth_headers, second_user):
        """reply_to_id из чужого чата → 404, сообщение не создаётся."""
        conv_id = self._create_direct(client, auth_headers, second_user)
        resp = client.post(
            f"/api/chat/conversations/{conv_id}/messages/with-attachment",
            data={"reply_to_id": "999999"},
            files={"file": ("a.png", b"x", "image/png")},
            headers=auth_headers,
        )
        assert resp.status_code == 404


# ============================================================================
# Изоляция организаций
# ============================================================================


class TestChatTenantIsolation:
    """Чаты не должны связывать сотрудников разных организаций."""

    @pytest.fixture
    def two_orgs(self, client, db_session):
        from app.models import (
            OrganizationModel,
            RolePermissionModel,
            TaskModel,
            UserModel,
            UserRole,
        )
        from app.services.auth import get_password_hash

        org1 = OrganizationModel(name="Org One", slug="chat-org-one")
        org2 = OrganizationModel(name="Org Two", slug="chat-org-two")
        db_session.add_all([org1, org2])
        db_session.commit()

        def make(username, role, org):
            user = UserModel(
                username=username,
                password_hash=get_password_hash("pass123"),
                full_name=username,
                role=role,
                is_active=True,
                organization_id=org.id,
            )
            db_session.add(user)
            db_session.commit()
            db_session.refresh(user)
            return user

        users = {
            "disp1": make("chatdisp1", UserRole.DISPATCHER.value, org1),
            "worker1": make("chatworker1", UserRole.WORKER.value, org1),
            "other1": make("chatother1", UserRole.WORKER.value, org1),
            "disp2": make("chatdisp2", UserRole.DISPATCHER.value, org2),
        }
        task1 = TaskModel(
            title="Org1 task",
            raw_address="Addr",
            status="NEW",
            priority="CURRENT",
            organization_id=org1.id,
            assigned_user_id=users["worker1"].id,
        )
        task2 = TaskModel(
            title="Org2 task",
            raw_address="Addr",
            status="NEW",
            priority="CURRENT",
            organization_id=org2.id,
        )
        db_session.add_all([task1, task2])
        for role in ("worker", "dispatcher"):
            db_session.add(
                RolePermissionModel(role=role, permission="view_tasks", is_allowed=True)
            )
        db_session.commit()

        def headers(key):
            resp = client.post(
                "/api/auth/login",
                data={"username": users[key].username, "password": "pass123"},
            )
            assert resp.status_code == 200
            return {"Authorization": f"Bearer {resp.json()['access_token']}"}

        return users, task1, task2, headers

    def test_direct_chat_with_foreign_org_user_404(self, client, two_orgs):
        users, _, _, headers = two_orgs
        resp = client.post(
            "/api/chat/conversations",
            json={"type": "direct", "member_user_ids": [users["disp2"].id]},
            headers=headers("disp1"),
        )
        assert resp.status_code == 404

    def test_group_and_add_members_skip_foreign_org_users(
        self, client, two_orgs, db_session
    ):
        from app.models.chat import ConversationMemberModel

        users, _, _, headers = two_orgs
        h = headers("disp1")
        resp = client.post(
            "/api/chat/conversations",
            json={
                "type": "group",
                "name": "Бригада",
                "member_user_ids": [users["worker1"].id, users["disp2"].id],
            },
            headers=h,
        )
        assert resp.status_code == 200
        conv_id = resp.json()["id"]
        client.post(
            f"/api/chat/conversations/{conv_id}/members",
            json={"user_ids": [users["disp2"].id]},
            headers=h,
        )
        member_ids = {
            row.user_id
            for row in db_session.query(ConversationMemberModel).filter_by(
                conversation_id=conv_id
            )
        }
        assert member_ids == {users["disp1"].id, users["worker1"].id}

    def test_cannot_create_chat_for_foreign_org_task(self, client, two_orgs):
        _, _, task2, headers = two_orgs
        h = headers("disp1")
        resp = client.post(
            "/api/chat/conversations",
            json={"type": "task", "task_id": task2.id},
            headers=h,
        )
        assert resp.status_code == 403
        assert client.get(f"/api/chat/task/{task2.id}", headers=h).status_code == 403

    def test_worker_cannot_join_chat_of_unassigned_task(self, client, two_orgs):
        _, task1, _, headers = two_orgs
        ok = client.get(f"/api/chat/task/{task1.id}", headers=headers("worker1"))
        assert ok.status_code == 200
        resp = client.get(f"/api/chat/task/{task1.id}", headers=headers("other1"))
        assert resp.status_code == 403
