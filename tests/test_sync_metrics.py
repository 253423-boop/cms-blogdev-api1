"""Tests for the metric synchronization bridge endpoint in API 1."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.integrations.api3_sync import (
    API3SyncConfigurationError,
    API3SyncConflictError,
    API3SyncError,
    API3SyncUnavailableError,
    trigger_api3_sync,
)
from app.main import app
from app.models import Sesion, Sitio, Usuario

ORIGIN = "https://admin.test"
TOKEN = "c" * 43


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def sync_resources():
    hasher = PasswordHasher()
    user = Usuario(
        email=f"sync-{uuid4()}@example.test",
        password_hash=hasher.hash("Sync-password-42"),
        activo=True,
    )
    site = Sitio(
        slug=f"sync-{uuid4()}",
        nombre="Sitio Sync",
        editorial_habilitado=True,
        revision_actual=0,
    )
    with Session(get_engine(), expire_on_commit=False) as session:
        with session.begin():
            session.add_all([user, site])
    yield user, site
    with get_engine().begin() as connection:
        connection.execute(delete(Sesion).where(Sesion.usuario_id == user.usuario_id))
        connection.execute(delete(Sitio).where(Sitio.sitio_id == site.sitio_id))
        connection.execute(delete(Usuario).where(Usuario.usuario_id == user.usuario_id))


async def authenticate(client: httpx.AsyncClient, user: Usuario) -> str:
    response = await client.post(
        "/auth/login",
        json={"email": user.email, "password": "Sync-password-42"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200
    return response.headers[CSRF_HEADER_NAME]


def test_sync_metrics_requires_authentication(sync_resources) -> None:
    _, site = sync_resources

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            response = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                headers={"Origin": ORIGIN},
            )
            assert response.status_code == 401

    run(scenario())


def test_sync_metrics_requires_csrf_and_origin(sync_resources) -> None:
    user, site = sync_resources

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            csrf = await authenticate(client, user)

            # Missing CSRF header -> 403
            no_csrf = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                headers={"Origin": ORIGIN},
            )
            assert no_csrf.status_code == 403

            # Disallowed Origin -> 403
            bad_origin = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                headers={"Origin": "https://evil.test", CSRF_HEADER_NAME: csrf},
            )
            assert bad_origin.status_code == 403

    run(scenario())


def test_sync_metrics_checks_site_existence(sync_resources) -> None:
    user, _ = sync_resources
    missing_id = uuid4()

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            csrf = await authenticate(client, user)
            response = await client.post(
                f"/sitios/{missing_id}/metricas/sincronizar",
                headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf},
            )
            assert response.status_code == 404
            assert response.json()["detail"]["codigo"] == "RECURSO_NO_ENCONTRADO"

    run(scenario())


def test_sync_metrics_validates_dates(sync_resources) -> None:
    user, site = sync_resources

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            csrf = await authenticate(client, user)

            # end_date before start_date
            inverted = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                json={"start_date": "2026-11-10", "end_date": "2026-11-01"},
                headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf},
            )
            assert inverted.status_code == 422

            # start_date without end_date
            single = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                json={"start_date": "2026-11-01"},
                headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf},
            )
            assert single.status_code == 422

    run(scenario())


def test_sync_metrics_success_calls_api3(sync_resources, monkeypatch) -> None:
    user, site = sync_resources

    api3_response_data = {
        "site_id": str(site.sitio_id),
        "start_date": "2026-11-01",
        "end_date": "2026-11-07",
        "total_records": 12,
        "details": [
            {"source": "ga4", "records_synced": 5, "status": "completed", "error": None},
            {"source": "search_console", "records_synced": 7, "status": "completed", "error": None},
        ],
    }

    mock_trigger = AsyncMock(return_value=api3_response_data)
    monkeypatch.setattr("app.services.sitios.trigger_api3_sync", mock_trigger)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            csrf = await authenticate(client, user)
            response = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                json={"source": "all", "start_date": "2026-11-01", "end_date": "2026-11-07"},
                headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf},
            )
            assert response.status_code == 200
            data = response.json()
            assert data["site_id"] == str(site.sitio_id)
            assert data["total_records"] == 12
            assert len(data["details"]) == 2

            mock_trigger.assert_awaited_once()
            call_kwargs = mock_trigger.await_args.kwargs
            assert call_kwargs["sitio_id"] == site.sitio_id
            assert call_kwargs["source"] == "all"
            assert call_kwargs["start_date"] == date(2026, 11, 1)
            assert call_kwargs["end_date"] == date(2026, 11, 7)

    run(scenario())


def test_sync_metrics_handles_conflict_from_api3(sync_resources, monkeypatch) -> None:
    user, site = sync_resources

    mock_trigger = AsyncMock(
        side_effect=API3SyncConflictError("Ya existe una sincronizacion en curso para este sitio.")
    )
    monkeypatch.setattr("app.services.sitios.trigger_api3_sync", mock_trigger)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            csrf = await authenticate(client, user)
            response = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf},
            )
            assert response.status_code == 409
            assert response.json()["detail"]["codigo"] == "SINCRONIZACION_EN_CURSO"

    run(scenario())


def test_sync_metrics_handles_network_failure(sync_resources, monkeypatch) -> None:
    user, site = sync_resources

    mock_trigger = AsyncMock(
        side_effect=API3SyncUnavailableError("No fue posible conectar con el servicio de analitica.")
    )
    monkeypatch.setattr("app.services.sitios.trigger_api3_sync", mock_trigger)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            csrf = await authenticate(client, user)
            response = await client.post(
                f"/sitios/{site.sitio_id}/metricas/sincronizar",
                headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf},
            )
            assert response.status_code == 503
            assert response.json()["detail"]["codigo"] == "SERVICIO_METRICAS_NO_DISPONIBLE"

    run(scenario())


def test_trigger_api3_sync_direct_integration() -> None:
    sitio_id = uuid4()
    settings = Settings(
        api3_base_url="https://api3.test",
        api3_service_token=TOKEN,
        api3_http_timeout_seconds=5,
    )
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "site_id": str(sitio_id),
                "start_date": "2026-11-01",
                "end_date": "2026-11-07",
                "total_records": 10,
                "details": [],
            },
            request=request,
        )

    async def scenario() -> None:
        result = await trigger_api3_sync(
            settings=settings,
            sitio_id=sitio_id,
            source="ga4",
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 7),
            transport=httpx.MockTransport(handler),
        )
        assert result["site_id"] == str(sitio_id)
        assert result["total_records"] == 10
        assert captured[0].method == "POST"
        assert captured[0].url.path == "/api/sync"
        assert captured[0].headers["authorization"] == f"Bearer {TOKEN}"

    run(scenario())


def test_trigger_api3_sync_unconfigured_settings() -> None:
    settings = Settings(
        api3_base_url=None,
        api3_service_token=None,
    )

    async def scenario() -> None:
        with pytest.raises(API3SyncUnavailableError):
            await trigger_api3_sync(
                settings=settings,
                sitio_id=uuid4(),
            )

    run(scenario())
