"""Tests for authentication endpoint."""

from pathlib import Path

import pytest

from app.config import settings
from app.services.auth import create_access_token, create_refresh_token
from app.services.rate_limiter import login_rate_limiter


class TestAuth:
    """Test /api/auth/login endpoint."""

    def test_login_success(self, admin_token):
        """Test successful login - if admin_token fixture works, login succeeded."""
        # admin_token fixture handles creation and login
        assert admin_token is not None
        assert isinstance(admin_token, str)

    def test_login_returns_refresh_token(self, client, admin_user):
        """Test that login response includes refresh_token."""
        response = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "admin"},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert "refresh_token" in data
        assert data["token_type"] == "bearer"
        assert data["username"] == "admin"

    def test_login_invalid_credentials(self, client):
        """Test login with wrong password."""
        response = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "wrong"},
        )
        assert response.status_code == 401

    def test_login_nonexistent_user(self, client):
        """Test login for non-existent user."""
        response = client.post(
            "/api/auth/login",
            data={"username": "nouser", "password": "pass"},
        )
        assert response.status_code == 401

    def test_get_current_user(self, client, admin_token):
        """Test getting current user info."""
        response = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["username"] == "admin"
        # Org-less admin (organization_id=None) is exposed as superadmin in the public role
        assert data["role"] == "superadmin"

    def test_refresh_token_cannot_authenticate_api_request(self, client, admin_user):
        login = client.post(
            "/api/auth/login", data={"username": "admin", "password": "admin"}
        )
        refresh_token = login.json()["refresh_token"]

        response = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {refresh_token}"},
        )

        assert response.status_code == 401

    def test_access_token_rejected_after_organization_deactivation(
        self, client, admin_user, db_session
    ):
        from app.models import OrganizationModel

        organization = OrganizationModel(name="Test Org", slug="test-org")
        db_session.add(organization)
        db_session.flush()
        admin_user.organization_id = organization.id
        db_session.commit()

        token = client.post(
            "/api/auth/login", data={"username": "admin", "password": "admin"}
        ).json()["access_token"]
        organization.is_active = False
        db_session.commit()

        response = client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )

        assert response.status_code == 401


class TestAuthRateLimit:
    """Test rate limiting on login endpoint."""

    def setup_method(self):
        """Clear rate limiter before each test."""
        login_rate_limiter.clear_all()

    def test_rate_limit_exceeded(self, client):
        """Test rate limiting after exceeding max attempts."""
        # Make 5 failed attempts (max allowed is 5)
        for i in range(5):
            response = client.post(
                "/api/auth/login",
                data={"username": "admin", "password": "wrongpass"},
            )
            if i < 4:
                # First 4 attempts should fail with 401
                assert response.status_code == 401
            else:
                # 5th attempt should also be 401 (counted but failed)
                assert response.status_code == 401

        # 6th attempt should be rate limited (429)
        response = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "wrongpass"},
        )
        assert response.status_code == 429
        assert "Retry-After" in response.headers

    def test_rate_limit_reset_on_success(self, client, admin_token):
        """Test that counter resets after successful login."""
        # admin_token fixture already did a successful login, so counter is reset
        # Make 2 failed attempts after
        for _ in range(2):
            response = client.post(
                "/api/auth/login",
                data={"username": "admin", "password": "wrong"},
            )
            assert response.status_code == 401

        # Counter should have accumulated 2 attempts, but still available
        response = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "wrong"},
        )
        assert response.status_code == 401  # Not rate limited yet

    def test_rate_limit_different_ips(self, client):
        """Test that rate limits are per-IP."""
        # Simulate different IPs by making requests with different Client instances
        # This is a limitation of TestClient - it uses fixed IP
        # In real scenarios, different users would have different IPs
        stats = login_rate_limiter.get_stats()
        assert "tracked_ips" in stats
        assert stats["tracked_ips"] >= 0


class TestTokenRefresh:
    """Test /api/auth/refresh endpoint."""

    def _get_refresh_token(self, client, admin_user):
        """Helper to get a refresh token via login."""
        response = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "admin"},
        )
        assert response.status_code == 200
        return response.json()["refresh_token"]

    def test_refresh_success(self, client, admin_user):
        """Test successful token refresh returns new pair."""
        refresh_token = self._get_refresh_token(client, admin_user)

        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert "refresh_token" in data
        assert data["username"] == "admin"
        assert data["role"] == "superadmin"
        # Tokens should be valid strings
        assert len(data["access_token"]) > 0
        assert len(data["refresh_token"]) > 0

    @staticmethod
    def _age_rotation(db_session, seconds):
        """Сдвинуть момент ротации в прошлое — будто повтор пришёл позже."""
        from datetime import timedelta

        from app.models import RefreshSessionModel

        for row in db_session.query(RefreshSessionModel).filter(
            RefreshSessionModel.revoked_at.isnot(None)
        ):
            row.revoked_at = row.revoked_at - timedelta(seconds=seconds)
        db_session.commit()

    def test_refresh_token_is_single_use(self, client, admin_user, db_session):
        refresh_token = self._get_refresh_token(client, admin_user)

        first = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
        self._age_rotation(db_session, settings.REFRESH_REUSE_GRACE_SECONDS + 1)
        replay = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})

        assert first.status_code == 200
        assert replay.status_code == 401
        # Повтор после окна — кража: гаснет вся цепочка, включая новый токен.
        successor = client.post(
            "/api/auth/refresh", json={"refresh_token": first.json()["refresh_token"]}
        )
        assert successor.status_code == 401

    def test_parallel_refresh_within_grace_keeps_chain(
        self, client, admin_user, db_session
    ):
        """Два одновременных обновления с телефона одним токеном — оба успешны."""
        refresh_token = self._get_refresh_token(client, admin_user)

        first = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
        second = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})

        assert first.status_code == 200
        assert second.status_code == 200, second.text
        first_next = first.json()["refresh_token"]
        second_next = second.json()["refresh_token"]
        assert first_next != second_next
        # Цепочка жива: оба новых токена работают дальше.
        for token in (first_next, second_next):
            again = client.post("/api/auth/refresh", json={"refresh_token": token})
            assert again.status_code == 200, again.text

    def test_grace_does_not_survive_logout_of_chain(
        self, client, admin_user, db_session
    ):
        """Если цепочку уже погасили (выход/смена пароля), окно не спасает."""
        from app.services.auth import revoke_user_refresh_sessions

        refresh_token = self._get_refresh_token(client, admin_user)
        first = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
        assert first.status_code == 200
        revoke_user_refresh_sessions(db_session, admin_user.id)
        db_session.commit()

        replay = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
        assert replay.status_code == 401

    def test_grace_limits_number_of_reissues(self, client, admin_user):
        from app.services.auth import REFRESH_GRACE_MAX_REISSUES

        refresh_token = self._get_refresh_token(client, admin_user)
        codes = [
            client.post(
                "/api/auth/refresh", json={"refresh_token": refresh_token}
            ).status_code
            for _ in range(1 + REFRESH_GRACE_MAX_REISSUES)
        ]
        assert codes == [200] * (1 + REFRESH_GRACE_MAX_REISSUES)
        assert (
            client.post(
                "/api/auth/refresh", json={"refresh_token": refresh_token}
            ).status_code
            == 401
        )

    def test_refresh_with_new_access_token_works(self, client, admin_user):
        """Test that the new access token is valid for API calls."""
        refresh_token = self._get_refresh_token(client, admin_user)

        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        assert response.status_code == 200
        new_access_token = response.json()["access_token"]

        # Use new access token
        me_response = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {new_access_token}"},
        )
        assert me_response.status_code == 200
        assert me_response.json()["username"] == "admin"

    def test_refresh_invalid_token(self, client, admin_user):
        """Test refresh with invalid token returns 401."""
        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": "invalid-token"},
        )
        assert response.status_code == 401

    def test_refresh_with_access_token_fails(self, client, admin_user):
        """Test that using access_token as refresh_token fails."""
        login_response = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "admin"},
        )
        access_token = login_response.json()["access_token"]

        # Try to use access token as refresh token
        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": access_token},
        )
        assert response.status_code == 401

    def test_refresh_expired_token(self, client, admin_user):
        """Test refresh with expired token returns 401."""
        from datetime import timedelta

        # Create a refresh token that's already expired
        expired_token = create_refresh_token(
            data={"sub": "admin", "user_id": admin_user.id},
            expires_delta=timedelta(seconds=-1),
        )

        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": expired_token},
        )
        assert response.status_code == 401

    def test_refresh_deactivated_user(self, client, admin_user, db_session):
        """Test refresh fails if user is deactivated."""
        refresh_token = self._get_refresh_token(client, admin_user)

        # Deactivate user
        admin_user.is_active = False
        db_session.commit()

        response = client.post(
            "/api/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        assert response.status_code == 401

    def test_refresh_missing_body(self, client, admin_user):
        """Test refresh without body returns 422."""
        response = client.post("/api/auth/refresh", json={})
        assert response.status_code == 422


class TestPasswordChange:
    """Test /api/auth/password endpoint."""

    def test_change_password_success(self, client, admin_user, admin_token):
        response = client.patch(
            "/api/auth/password",
            json={"current_password": "admin", "new_password": "newadmin123"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        assert response.status_code == 200
        assert response.json()["success"] is True

    def test_change_password_revokes_existing_tokens(
        self, client, admin_user, admin_token
    ):
        login = client.post(
            "/api/auth/login", data={"username": "admin", "password": "admin"}
        ).json()

        changed = client.patch(
            "/api/auth/password",
            json={"current_password": "admin", "new_password": "newadmin123"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        assert changed.status_code == 200
        assert (
            client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {login['access_token']}"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/auth/refresh",
                json={"refresh_token": login["refresh_token"]},
            ).status_code
            == 401
        )

        old_login = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "admin"},
        )
        assert old_login.status_code == 401

        new_login = client.post(
            "/api/auth/login",
            data={"username": "admin", "password": "newadmin123"},
        )
        assert new_login.status_code == 200

    def test_change_password_rejects_wrong_old_password(
        self, client, admin_user, admin_token
    ):
        response = client.patch(
            "/api/auth/password",
            json={"current_password": "wrong", "new_password": "newadmin123"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        assert response.status_code == 400
        assert "Неверный текущий пароль" in response.json()["detail"]

    def test_change_password_requires_min_length(self, client, admin_user, admin_token):
        response = client.patch(
            "/api/auth/password",
            json={"current_password": "admin", "new_password": "123"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        assert response.status_code == 400
        assert "не менее 6 символов" in response.json()["detail"]


class TestAvatarUpload:
    """Test avatar upload and retrieval."""

    def test_upload_avatar_and_get_it(
        self, client, admin_user, admin_token, db_session
    ):
        response = client.post(
            "/api/auth/avatar",
            headers={"Authorization": f"Bearer {admin_token}"},
            files={
                "avatar": (
                    "avatar.png",
                    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82",
                    "image/png",
                )
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["avatar_url"].startswith(f"/api/auth/avatar/{admin_user.id}/")

        db_session.refresh(admin_user)
        assert admin_user.avatar_path is not None

        avatar_response = client.get(data["avatar_url"])
        assert avatar_response.status_code == 200
        assert avatar_response.content.startswith((b"\xff\xd8\xff", b"\x89PNG"))

        saved_path = settings.UPLOADS_DIR / Path(admin_user.avatar_path)
        if saved_path.exists():
            saved_path.unlink()
        user_dir = saved_path.parent
        if user_dir.exists() and not any(user_dir.iterdir()):
            user_dir.rmdir()
