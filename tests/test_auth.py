import asyncio
from datetime import datetime, timedelta, timezone
import logging
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME, hash_token
from app.main import app
from app.models import Sesion, Usuario
from app.services.auth import ABSOLUTE_SESSION_LIMIT, INACTIVITY_LIMIT, utc_now


ALLOWED_ORIGIN = "https://admin.test"


@pytest.fixture
def user_factory():
    created_ids: list[UUID] = []

    def create(*, active: bool = True, password: str = "Correct-password-42") -> tuple[Usuario, str]:
        user = Usuario(
            usuario_id=uuid4(),
            email=f"admin-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash(password),
            activo=active,
        )
        with Session(get_engine()) as session:
            with session.begin():
                session.add(user)
            created_ids.append(user.usuario_id)
        return user, password

    yield create

    with get_engine().begin() as connection:
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(created_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(created_ids)))


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://api.test",
    )


async def login_client(client: httpx.AsyncClient, email: str, password: str) -> httpx.Response:
    return await client.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers={"Origin": ALLOWED_ORIGIN},
    )


def session_cookie_headers(response: httpx.Response) -> list[str]:
    return [
        value
        for value in response.headers.get_list("set-cookie")
        if value.startswith("cms_blogdev_session=")
    ]


def cookie_max_age(cookie_header: str) -> int:
    return int(next(part.split("=", 1)[1] for part in cookie_header.split("; ") if part.startswith("Max-Age=")))


def test_login_creates_hashed_session_cookie_and_csrf_token(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            response = await login_client(client, f"  {user.email.upper()}  ", password)
            assert response.status_code == 200
            assert response.json()["usuario_id"] == str(user.usuario_id)
            assert response.json()["email"] == user.email
            assert response.json()["rol"] == "ADMINISTRADOR"
            assert CSRF_HEADER_NAME in response.headers
            assert "cms_blogdev_session=" in response.headers["set-cookie"]
            assert "HttpOnly" in response.headers["set-cookie"]
            assert "SameSite=lax" in response.headers["set-cookie"]
            assert "Secure" not in response.headers["set-cookie"]
            assert response.headers["access-control-expose-headers"] == CSRF_HEADER_NAME

            raw_token = client.cookies.get("cms_blogdev_session")
            csrf_token = response.headers[CSRF_HEADER_NAME]
            assert raw_token is not None
            with Session(get_engine()) as session:
                db_session = session.scalar(
                    select(Sesion).where(Sesion.usuario_id == user.usuario_id)
                )
                assert db_session is not None
                assert db_session.token_hash == hash_token(raw_token)
                assert db_session.csrf_hash == hash_token(csrf_token)
                assert db_session.token_hash != raw_token
                assert db_session.csrf_hash != csrf_token

    run(scenario())


def test_login_emits_timing_events_without_sensitive_values(user_factory, caplog) -> None:
    user, password = user_factory()
    caplog.set_level(logging.INFO)

    async def scenario() -> None:
        async with await new_client() as client:
            response = await login_client(client, user.email, password)
            assert response.status_code == 200
            raw_token = client.cookies.get("cms_blogdev_session")
            csrf_token = response.headers[CSRF_HEADER_NAME]
            assert raw_token is not None

            for event in (
                "event=auth_login_user_query",
                "event=auth_login_password_verification",
                "event=auth_login_session_flush",
                "event=auth_login_database_commit",
            ):
                assert event in caplog.text
            assert "duration_ms=" in caplog.text
            assert user.email not in caplog.text
            assert password not in caplog.text
            assert raw_token not in caplog.text
            assert csrf_token not in caplog.text

    run(scenario())


@pytest.mark.parametrize("active,password", [(True, "incorrecta"), (False, "Correct-password-42")])
def test_invalid_credentials_do_not_reveal_account_state(user_factory, active: bool, password: str) -> None:
    user, _ = user_factory(active=active)

    async def scenario() -> None:
        async with await new_client() as client:
            response = await login_client(client, user.email, password)
            assert response.status_code == 401
            assert response.json() == {
                "detail": {
                    "codigo": "CREDENCIALES_INVALIDAS",
                    "mensaje": "No fue posible autenticar la solicitud.",
                }
            }

    run(scenario())


def test_unknown_user_and_invalid_body_are_safe() -> None:
    async def scenario() -> None:
        async with await new_client() as client:
            unknown = await login_client(client, "missing@example.test", "incorrecta")
            assert unknown.status_code == 401
            assert unknown.json()["detail"]["codigo"] == "CREDENCIALES_INVALIDAS"

            invalid = await client.post(
                "/auth/login",
                json={"email": "not-an-email", "password": "secret"},
                headers={"Origin": ALLOWED_ORIGIN},
            )
            assert invalid.status_code == 422
            assert invalid.json()["detail"]["codigo"] == "VALIDACION_INVALIDA"
            assert "secret" not in str(invalid.json())

    run(scenario())


def test_origin_is_required_and_restricted(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            missing = await client.post("/auth/login", json={"email": user.email, "password": password})
            invalid = await client.post(
                "/auth/login",
                json={"email": user.email, "password": password},
                headers={"Origin": "https://unknown.test"},
            )
            assert missing.status_code == 403
            assert invalid.status_code == 403
            assert missing.json()["detail"]["codigo"] == "ORIGIN_NO_PERMITIDO"

    run(scenario())


def test_authenticated_me_does_not_require_csrf(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            assert login_response.status_code == 200
            response = await client.get("/auth/me")
            assert response.status_code == 200
            assert response.json()["usuario_id"] == str(user.usuario_id)
            refreshed = session_cookie_headers(response)
            assert len(refreshed) == 1
            assert "HttpOnly" in refreshed[0]
            assert "SameSite=lax" in refreshed[0]
            assert "Path=/" in refreshed[0]

    run(scenario())


@pytest.mark.parametrize("mode", ["inactivity", "absolute", "revoked"])
def test_invalid_sessions_are_rejected(user_factory, mode: str) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            assert login_response.status_code == 200
            token = client.cookies.get("cms_blogdev_session")
            assert token is not None
            with Session(get_engine()) as session:
                with session.begin():
                    db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                    assert db_session is not None
                    now = utc_now()
                    if mode == "inactivity":
                        db_session.vence_en = now - timedelta(seconds=1)
                    elif mode == "absolute":
                        db_session.creada_en = now - ABSOLUTE_SESSION_LIMIT - timedelta(seconds=1)
                        db_session.vence_en = now + INACTIVITY_LIMIT
                    else:
                        db_session.revocada_en = now
            response = await client.get("/auth/me")
            assert response.status_code == 401
            assert response.json()["detail"]["codigo"] == "SESION_INVALIDA"
            assert session_cookie_headers(response) == []

    run(scenario())


def test_logout_requires_csrf_and_revokes_session(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            csrf_token = login_response.headers[CSRF_HEADER_NAME]
            missing = await client.post("/auth/logout", headers={"Origin": ALLOWED_ORIGIN})
            invalid = await client.post(
                "/auth/logout",
                headers={"Origin": ALLOWED_ORIGIN, CSRF_HEADER_NAME: "incorrecto"},
            )
            assert missing.status_code == 403
            assert invalid.status_code == 403
            response = await client.post(
                "/auth/logout",
                headers={"Origin": ALLOWED_ORIGIN, CSRF_HEADER_NAME: csrf_token},
            )
            assert response.status_code == 204
            cleared = session_cookie_headers(response)
            assert len(cleared) == 1
            assert "Max-Age=0" in cleared[0]
            assert (await client.get("/auth/me")).status_code == 401

    run(scenario())


def test_activity_renews_cookie_without_exceeding_absolute_expiration(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            token = client.cookies.get("cms_blogdev_session")
            assert token is not None
            with Session(get_engine()) as session:
                with session.begin():
                    db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                    assert db_session is not None
                    now = utc_now()
                    db_session.creada_en = now - ABSOLUTE_SESSION_LIMIT + timedelta(minutes=10)
                    db_session.vence_en = now + timedelta(minutes=1)
            response = await client.get("/auth/me")
            assert response.status_code == 200
            refreshed = session_cookie_headers(response)
            assert len(refreshed) == 1
            assert 0 < cookie_max_age(refreshed[0]) <= 600
            with Session(get_engine()) as session:
                db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                assert db_session is not None
                assert db_session.vence_en <= db_session.creada_en + ABSOLUTE_SESSION_LIMIT

    run(scenario())


def test_authenticated_activity_persists_sliding_expiration_and_cookie_max_age(user_factory, monkeypatch) -> None:
    user, password = user_factory()
    activity_time = utc_now()
    absolute_expiration = activity_time + timedelta(minutes=10)
    expected_expiration = min(activity_time + INACTIVITY_LIMIT, absolute_expiration)

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            token = client.cookies.get("cms_blogdev_session")
            assert login_response.status_code == 200
            assert token is not None
            with Session(get_engine()) as session:
                with session.begin():
                    db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                    assert db_session is not None
                    db_session.creada_en = absolute_expiration - ABSOLUTE_SESSION_LIMIT
                    db_session.ultima_actividad_en = activity_time - timedelta(minutes=5)
                    db_session.vence_en = activity_time + timedelta(minutes=1)

            response = await client.get("/auth/me")
            assert response.status_code == 200
            refreshed = session_cookie_headers(response)
            assert len(refreshed) == 1

            with Session(get_engine()) as session:
                db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                assert db_session is not None
                assert db_session.ultima_actividad_en == activity_time
                assert db_session.vence_en == expected_expiration
                assert db_session.vence_en <= activity_time + INACTIVITY_LIMIT
                assert db_session.vence_en <= db_session.creada_en + ABSOLUTE_SESSION_LIMIT
                remaining_seconds = int((db_session.vence_en - datetime.now(timezone.utc)).total_seconds())
                assert 0 < cookie_max_age(refreshed[0]) <= remaining_seconds

    monkeypatch.setattr("app.services.auth.utc_now", lambda: activity_time)
    run(scenario())


def test_expired_session_token_cannot_be_recovered_by_reuse(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            token = client.cookies.get("cms_blogdev_session")
            assert login_response.status_code == 200
            assert token is not None
            with Session(get_engine()) as session:
                with session.begin():
                    db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                    assert db_session is not None
                    db_session.vence_en = utc_now() - timedelta(seconds=1)

            client.cookies.clear()
            headers = {"Cookie": f"cms_blogdev_session={token}"}
            first_attempt = await client.get("/auth/me", headers=headers)
            second_attempt = await client.get("/auth/me", headers=headers)
            assert first_attempt.status_code == 401
            assert second_attempt.status_code == 401
            assert session_cookie_headers(first_attempt) == []
            assert session_cookie_headers(second_attempt) == []

    run(scenario())


def test_renewed_secure_cookie_preserves_configured_security_attributes(user_factory, monkeypatch) -> None:
    user, password = user_factory()
    monkeypatch.setenv("COOKIE_SECURE", "true")
    monkeypatch.setenv("COOKIE_SAMESITE", "strict")
    get_settings.cache_clear()

    try:
        async def scenario() -> None:
            async with await new_client() as client:
                login_response = await login_client(client, user.email, password)
                assert login_response.status_code == 200
                response = await client.get("/auth/me")
                assert response.status_code == 200
                refreshed = session_cookie_headers(response)
                assert len(refreshed) == 1
                assert "HttpOnly" in refreshed[0]
                assert "Secure" in refreshed[0]
                assert "SameSite=strict" in refreshed[0]
                assert "Path=/" in refreshed[0]

        run(scenario())
    finally:
        get_settings.cache_clear()


def test_production_settings_require_secure_cookies() -> None:
    with pytest.raises(ValueError, match="COOKIE_SECURE debe ser true en produccion"):
        Settings(app_environment="production", cookie_secure=False)


def test_logout_persistently_revokes_original_token_without_renewal(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            token = client.cookies.get("cms_blogdev_session")
            csrf_token = login_response.headers[CSRF_HEADER_NAME]
            assert login_response.status_code == 200
            assert token is not None
            response = await client.post(
                "/auth/logout",
                headers={"Origin": ALLOWED_ORIGIN, CSRF_HEADER_NAME: csrf_token},
            )
            assert response.status_code == 204
            cleared = session_cookie_headers(response)
            assert len(cleared) == 1
            assert "Max-Age=0" in cleared[0]
            with Session(get_engine()) as session:
                db_session = session.scalar(select(Sesion).where(Sesion.token_hash == hash_token(token)))
                assert db_session is not None
                assert db_session.revocada_en is not None

            client.cookies.clear()
            reused = await client.get("/auth/me", headers={"Cookie": f"cms_blogdev_session={token}"})
            assert reused.status_code == 401
            assert session_cookie_headers(reused) == []

    run(scenario())


def test_deactivated_user_does_not_receive_cookie_renewal(user_factory) -> None:
    user, password = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            login_response = await login_client(client, user.email, password)
            assert login_response.status_code == 200
            with Session(get_engine()) as session:
                with session.begin():
                    db_user = session.get(Usuario, user.usuario_id)
                    assert db_user is not None
                    db_user.activo = False
            response = await client.get("/auth/me")
            assert response.status_code == 401
            assert session_cookie_headers(response) == []

    run(scenario())


def test_login_rate_limit(user_factory) -> None:
    user, _ = user_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            for _ in range(5):
                response = await login_client(client, user.email, "incorrecta")
                assert response.status_code == 401
            blocked = await login_client(client, user.email, "incorrecta")
            assert blocked.status_code == 429
            assert blocked.json()["detail"]["codigo"] == "LIMITE_LOGIN_EXCEDIDO"

    run(scenario())
