"""Регрессионные тесты P0-безопасности: SSRF Beward, RBAC security API,
маскирование паролей в логах аудита и db_backup.
"""

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AddressModel, OrganizationModel, UserModel
from app.services import beward
from app.services.auth import create_access_token, get_password_hash
from app.services.db_backup import _sanitize_cmd_for_log
from app.utils.log_redaction import redact


class TestBewardSSRFProtection:
    @pytest.mark.parametrize(
        "bad_ip",
        [
            "127.0.0.1",
            "169.254.169.254",
            "docker-proxy",
            "localhost",
            "10.0.0.1",
            "192.168.1.1",
            "8.8.8.8",
            "0.0.0.0",
            "224.0.0.1",
            "http://10.80.1.1",
            "::1",
        ],
    )
    def test_rejects_disallowed_ips_and_hostnames(self, bad_ip: str):
        with pytest.raises(ValueError):
            beward.validate_panel_ip(bad_ip)

    def test_accepts_ip_in_allowed_cidr(self):
        assert beward.validate_panel_ip("10.80.42.15") == "10.80.42.15"

    def test_create_panel_api_rejects_ssrf_host(
        self, client_with_auth: TestClient, db_session: Session
    ):
        addr = AddressModel(address="ул. Тестовая, 1")
        db_session.add(addr)
        db_session.commit()
        db_session.refresh(addr)

        for bad_ip in ("docker-proxy", "127.0.0.1", "169.254.169.254"):
            resp = client_with_auth.post(
                f"/api/addresses/{addr.id}/panels",
                json={"ip": bad_ip, "port": 2375},
            )
            assert resp.status_code == 422, (bad_ip, resp.text)

        ok = client_with_auth.post(
            f"/api/addresses/{addr.id}/panels",
            json={"ip": "10.80.10.20", "port": 80},
        )
        assert ok.status_code == 201, ok.text


class TestSecurityAPISuperadminOnly:
    def test_org_admin_forbidden_on_security_endpoints(
        self, client: TestClient, db_session: Session
    ):
        org = OrganizationModel(name="OrgSec", slug="org-sec", is_active=True)
        db_session.add(org)
        db_session.flush()

        org_admin = UserModel(
            username="org_admin_sec",
            password_hash=get_password_hash("secret123"),
            full_name="Org Admin",
            role="admin",
            organization_id=org.id,
            is_active=True,
        )
        db_session.add(org_admin)
        db_session.commit()

        token = create_access_token(
            {"sub": org_admin.username, "user_id": org_admin.id, "role": "admin"}
        )
        headers = {"Authorization": f"Bearer {token}"}

        for method, path, body in [
            ("GET", "/api/admin/security/overview", None),
            ("GET", "/api/admin/security/blocked", None),
            ("POST", "/api/admin/security/blocked", {"ip_address": "1.2.3.4"}),
            ("DELETE", "/api/admin/security/blocked/1.2.3.4", None),
            ("GET", "/api/admin/security/allowlist", None),
            ("POST", "/api/admin/security/allowlist", {"ip_address": "1.2.3.4"}),
            ("DELETE", "/api/admin/security/allowlist/1.2.3.4", None),
            ("GET", "/api/admin/security/events", None),
        ]:
            resp = client.request(method, path, headers=headers, json=body)
            assert resp.status_code == 403, (method, path, resp.status_code, resp.text)

    def test_superadmin_allowed_on_security_overview(
        self, client_with_auth: TestClient
    ):
        resp = client_with_auth.get("/api/admin/security/overview")
        assert resp.status_code == 200


class TestSecretLogRedaction:
    def test_audit_user_update_does_not_log_plaintext_password(
        self, client_with_auth: TestClient, worker_user: UserModel, caplog
    ):
        secret_pwd = "UltraSecretP@ss999"
        with caplog.at_level(logging.INFO, logger="audit"):
            resp = client_with_auth.patch(
                f"/api/admin/users/{worker_user.id}",
                json={"password": secret_pwd, "full_name": "Updated Name"},
            )
        assert resp.status_code == 200, resp.text
        joined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert secret_pwd not in joined
        assert "***" in joined

    def test_db_backup_sanitizes_pgpassword_in_docker_cmd(self):
        cmd = [
            "docker",
            "exec",
            "-i",
            "-e",
            "PGPASSWORD=super_secret_pg_pass",
            "fieldworker_postgres",
            "pg_dump",
            "--no-owner",
        ]
        safe = _sanitize_cmd_for_log(cmd)
        assert "super_secret_pg_pass" not in safe
        assert "PGPASSWORD=***" in safe

    def test_log_redaction_masks_query_and_kv_secrets(self):
        assert "my_jwt" not in redact("GET /ws?token=my_jwt HTTP/1.1")
        assert "pg_pwd" not in redact("docker exec -e PGPASSWORD=pg_pwd pg_dump")


class TestUploadValidationAndEndpoints:
    def test_address_document_rejects_html_and_forged_pdf(
        self, client_with_auth: TestClient, db_session: Session
    ):
        addr = AddressModel(address="ул. Документная, 5")
        db_session.add(addr)
        db_session.commit()
        db_session.refresh(addr)

        bad_html = client_with_auth.post(
            f"/api/addresses/{addr.id}/documents",
            data={"name": "xss"},
            files={"file": ("evil.html", b"<script>alert(1)</script>", "text/html")},
        )
        assert bad_html.status_code == 400

        forged_pdf = client_with_auth.post(
            f"/api/addresses/{addr.id}/documents",
            data={"name": "fake"},
            files={"file": ("fake.pdf", b"not a pdf", "application/pdf")},
        )
        assert forged_pdf.status_code == 400

        ok_pdf = client_with_auth.post(
            f"/api/addresses/{addr.id}/documents",
            data={"name": "real"},
            files={"file": ("real.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
        )
        assert ok_pdf.status_code == 201, ok_pdf.text

    def test_health_probes_and_protected_info(
        self, client: TestClient, auth_headers: dict
    ):
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 200
        assert client.get("/api/info").status_code == 401
        assert client.get("/health/detailed").status_code == 401
        assert client.get("/api/info", headers=auth_headers).status_code == 200
        assert client.get("/health/detailed", headers=auth_headers).status_code == 200

    def test_dangerous_db_endpoints_blocked_in_production(
        self, client_with_auth: TestClient, monkeypatch
    ):
        from app.config import settings

        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "ALLOW_DANGEROUS_DB_ADMIN_IN_PROD", False)
        assert client_with_auth.post("/api/admin/db/seed").status_code == 403
        assert client_with_auth.delete("/api/admin/tasks").status_code == 403

    def test_deadlock_retry_decorator(self):
        from sqlalchemy.exc import OperationalError

        from app.utils.db_retry import retry_on_deadlock

        class FakeOrig(Exception):
            pgcode = "40P01"

        attempts = {"n": 0}

        @retry_on_deadlock(max_attempts=3, base_delay=0.001)
        def flaky():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise OperationalError("stmt", {}, FakeOrig("deadlock detected"))
            return "ok"

        assert flaky() == "ok"
        assert attempts["n"] == 3


class TestHttpOnlyRefreshAndCsrf:
    def test_cookie_refresh_requires_csrf_and_logout_revokes_session(
        self, client: TestClient, db_session: Session
    ):
        user = UserModel(
            username="cookie_user",
            password_hash=get_password_hash("cookiepass123"),
            full_name="Cookie User",
            role="worker",
            is_active=True,
        )
        db_session.add(user)
        db_session.commit()

        login_resp = client.post(
            "/api/auth/login",
            data={"username": "cookie_user", "password": "cookiepass123"},
        )
        assert login_resp.status_code == 200, login_resp.text
        refresh_cookie = login_resp.cookies.get("fw_refresh_token")
        csrf_cookie = login_resp.cookies.get("fw_csrf_token")
        assert refresh_cookie
        assert csrf_cookie
        set_cookie_headers = login_resp.headers.get_list("set-cookie")
        refresh_header = next(h for h in set_cookie_headers if "fw_refresh_token=" in h)
        assert "httponly" in refresh_header.lower()
        assert "samesite=lax" in refresh_header.lower()

        # Без X-CSRF-Token cookie-refresh должен быть отклонён (403)
        no_csrf = client.post("/api/auth/refresh")
        assert no_csrf.status_code == 403

        # С валидным X-CSRF-Token — успешная ротация
        ok_refresh = client.post(
            "/api/auth/refresh",
            headers={"X-CSRF-Token": csrf_cookie},
        )
        assert ok_refresh.status_code == 200, ok_refresh.text
        new_csrf = ok_refresh.cookies.get("fw_csrf_token")
        new_refresh = ok_refresh.json()["refresh_token"]
        assert new_csrf

        # Logout отзывает сессию и очищает cookie
        logout_resp = client.post(
            "/api/auth/logout",
            headers={"X-CSRF-Token": new_csrf},
        )
        assert logout_resp.status_code == 200
        assert logout_resp.json()["revoked"] is True

        # Повторный refresh погашенным токеном отклонён
        after_logout = client.post(
            "/api/auth/refresh",
            json={"refresh_token": new_refresh},
        )
        assert after_logout.status_code == 401


class TestAuditEventsAndPersonalData:
    def test_personal_data_export_and_self_delete(
        self, client: TestClient, db_session: Session, auth_headers: dict
    ):
        user = UserModel(
            username="pd_subject",
            password_hash=get_password_hash("pdpass123"),
            full_name="Иван Персональный",
            email="ivan@example.com",
            phone="+79990001122",
            role="worker",
            is_active=True,
        )
        db_session.add(user)
        db_session.commit()
        db_session.refresh(user)

        token = create_access_token(
            {"sub": user.username, "user_id": user.id, "role": "worker"}
        )
        user_headers = {"Authorization": f"Bearer {token}"}

        export_resp = client.get("/api/auth/my-data/export", headers=user_headers)
        assert export_resp.status_code == 200, export_resp.text
        exported = export_resp.json()
        assert exported["account"]["email"] == "ivan@example.com"
        assert "attachment;" in export_resp.headers.get("content-disposition", "")

        # Неверный пароль не даёт удалить аккаунт
        bad_del = client.post(
            "/api/auth/account/delete",
            headers=user_headers,
            json={"password": "wrong"},
        )
        assert bad_del.status_code == 400

        # Корректный пароль обезличивает ПДн и деактивирует пользователя
        ok_del = client.post(
            "/api/auth/account/delete",
            headers=user_headers,
            json={"password": "pdpass123"},
        )
        assert ok_del.status_code == 200, ok_del.text
        db_session.refresh(user)
        assert user.is_active is False
        assert user.email is None
        assert user.phone is None
        assert user.full_name == "Удалённый пользователь"

        # Проверяем, что superadmin может читать /api/admin/security/audit
        audit_resp = client.get("/api/admin/security/audit", headers=auth_headers)
        assert audit_resp.status_code == 200
        assert isinstance(audit_resp.json(), list)


class TestCircuitBreakerAndIdempotentTaskCreate:
    def test_circuit_breaker_opens_and_recovers(self):
        from app.utils.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError

        cb = CircuitBreaker("test-svc", failure_threshold=2, recovery_timeout=60.0)
        assert cb.state == "closed"
        cb.record_failure()
        assert cb.allow_request() is True
        cb.record_failure()
        assert cb.state == "open"
        assert cb.allow_request() is False
        with pytest.raises(CircuitBreakerOpenError):
            cb.check()
        cb.record_success()
        assert cb.state == "closed"
        assert cb.allow_request() is True

    def test_create_task_idempotency_key_prevents_duplicates(
        self, client_with_auth: TestClient
    ):
        headers = {"Idempotency-Key": "task-create-unique-001"}
        payload = {
            "title": "Идемпотентная заявка",
            "address": "ул. Ленина, д. 1",
            "priority": "CURRENT",
        }
        r1 = client_with_auth.post("/api/tasks", json=payload, headers=headers)
        assert r1.status_code == 200, r1.text
        r2 = client_with_auth.post("/api/tasks", json=payload, headers=headers)
        assert r2.status_code == 200, r2.text
        assert r1.json()["id"] == r2.json()["id"]
        assert r1.json()["task_number"] == r2.json()["task_number"]

    def test_security_headers_present_on_api_response(self, client: TestClient):
        resp = client.get("/health/live")
        assert resp.status_code == 200
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
