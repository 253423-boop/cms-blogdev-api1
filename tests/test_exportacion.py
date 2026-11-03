import asyncio
from copy import deepcopy
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.main import app
from app.models import EntregaPendiente, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario


API2_TEST_TOKEN = "a" * 43
ORIGIN = "https://admin.test"
SHA256 = "a" * 64


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")


@pytest.fixture
def api2_token(monkeypatch):
    monkeypatch.setenv("API2_SERVICE_TOKEN", API2_TEST_TOKEN)
    get_settings.cache_clear()
    yield API2_TEST_TOKEN
    get_settings.cache_clear()


@pytest.fixture
def export_fixture():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def create() -> tuple[Usuario, str, Sitio, dict[str, object], dict[str, object]]:
        password = "Export-password-42"
        user = Usuario(
            email=f"export-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash(password),
            activo=True,
        )
        site = Sitio(
            sitio_id=uuid4(),
            slug=f"export-{uuid4()}",
            nombre="Sitio de exportacion",
            editorial_habilitado=True,
            revision_actual=2,
        )
        first_snapshot = {"sitio": {"slug": site.slug, "version": 1}, "publicaciones": []}
        current_snapshot = {"sitio": {"slug": site.slug, "version": 2}, "publicaciones": [{"slug": "actual"}]}
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all(
                    [
                        user,
                        site,
                        RevisionSitio(
                            sitio_id=site.sitio_id,
                            revision_sitio=1,
                            snapshot_publico=first_snapshot,
                            checksum_snapshot=SHA256,
                            motivo="snapshot historico",
                        ),
                        RevisionSitio(
                            sitio_id=site.sitio_id,
                            revision_sitio=2,
                            snapshot_publico=current_snapshot,
                            checksum_snapshot="b" * 64,
                            motivo="snapshot actual",
                        ),
                    ]
                )
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return user, password, site, first_snapshot, current_snapshot

    yield create

    with get_engine().begin() as connection:
        request_ids = select(SolicitudConstruccion.solicitud_id).where(
            SolicitudConstruccion.sitio_id.in_(site_ids)
        )
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))


async def authenticate(client: httpx.AsyncClient, email: str, password: str) -> None:
    response = await client.post("/auth/login", json={"email": email, "password": password}, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    assert CSRF_HEADER_NAME in response.headers


def service_headers(token: str = API2_TEST_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def assert_invalid_credential(response: httpx.Response) -> None:
    assert response.status_code == 401
    assert response.json() == {
        "detail": {
            "codigo": "CREDENCIAL_SERVICIO_INVALIDA",
            "mensaje": "Credencial de servicio invalida.",
        }
    }
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"


def test_export_requires_api2_bearer_and_ignores_administrative_cookies(api2_token, export_fixture) -> None:
    user, password, site, _, _ = export_fixture()
    path = f"/sitios/{site.sitio_id}/revisiones/1/exportacion"

    async def scenario() -> None:
        async with await new_client() as client:
            for headers in ({}, service_headers("b" * 43), {"Authorization": "Bearer"}, {"Authorization": "Basic ignored"}):
                response = await client.get(path, headers=headers)
                assert_invalid_credential(response)
                assert "b" * 43 not in response.text

        async with await new_client() as administrative_client:
            await authenticate(administrative_client, user.email, password)
            no_bearer = await administrative_client.get(path)
            assert_invalid_credential(no_bearer)
            assert "cms_blogdev_session=" not in " ".join(no_bearer.headers.get_list("set-cookie"))
            invalid_bearer = await administrative_client.get(path, headers=service_headers("b" * 43))
            assert_invalid_credential(invalid_bearer)
            exported = await administrative_client.get(path, headers=service_headers())
            assert exported.status_code == 200
            assert "cms_blogdev_session=" not in " ".join(exported.headers.get_list("set-cookie"))

    run(scenario())


def test_export_returns_persisted_historical_snapshot_without_mutations(api2_token, export_fixture) -> None:
    _, _, site, historical_snapshot, current_snapshot = export_fixture()
    path = f"/sitios/{site.sitio_id}/revisiones/1/exportacion"

    with Session(get_engine()) as session:
        counts_before = (
            session.scalar(select(func.count()).select_from(RevisionSitio).where(RevisionSitio.sitio_id == site.sitio_id)),
            session.scalar(select(func.count()).select_from(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id == site.sitio_id)),
            session.scalar(
                select(func.count()).select_from(EntregaPendiente).where(
                    EntregaPendiente.referencia_id.in_(
                        select(SolicitudConstruccion.solicitud_id).where(
                            SolicitudConstruccion.sitio_id == site.sitio_id
                        )
                    )
                )
            ),
        )
        stored_snapshot = deepcopy(session.get(RevisionSitio, (site.sitio_id, 1)).snapshot_publico)

    async def scenario() -> None:
        async with await new_client() as client:
            historical = await client.get(path, headers=service_headers())
            assert historical.status_code == 200
            assert historical.json() == {"snapshot_publico": historical_snapshot, "checksum_snapshot": SHA256}
            assert historical.headers["cache-control"] == "no-store"
            assert historical.headers["x-content-type-options"] == "nosniff"
            current = await client.get(
                f"/sitios/{site.sitio_id}/revisiones/2/exportacion", headers=service_headers()
            )
            assert current.status_code == 200
            assert current.json()["snapshot_publico"] == current_snapshot

    run(scenario())

    with Session(get_engine()) as session:
        revision = session.get(RevisionSitio, (site.sitio_id, 1))
        assert revision is not None
        assert revision.snapshot_publico == stored_snapshot
        counts_after = (
            session.scalar(select(func.count()).select_from(RevisionSitio).where(RevisionSitio.sitio_id == site.sitio_id)),
            session.scalar(select(func.count()).select_from(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id == site.sitio_id)),
            session.scalar(
                select(func.count()).select_from(EntregaPendiente).where(
                    EntregaPendiente.referencia_id.in_(
                        select(SolicitudConstruccion.solicitud_id).where(
                            SolicitudConstruccion.sitio_id == site.sitio_id
                        )
                    )
                )
            ),
        )
        assert counts_after == counts_before


def test_export_validation_and_not_found_errors(api2_token, export_fixture) -> None:
    _, _, site, _, _ = export_fixture()

    async def scenario() -> None:
        async with await new_client() as client:
            headers = service_headers()
            assert (await client.get("/sitios/not-a-uuid/revisiones/1/exportacion", headers=headers)).status_code == 422
            assert (await client.get(f"/sitios/{site.sitio_id}/revisiones/-1/exportacion", headers=headers)).status_code == 422
            assert (await client.get(f"/sitios/{site.sitio_id}/revisiones/not-a-number/exportacion", headers=headers)).status_code == 422
            missing_site = await client.get(f"/sitios/{uuid4()}/revisiones/1/exportacion", headers=headers)
            missing_revision = await client.get(f"/sitios/{site.sitio_id}/revisiones/99/exportacion", headers=headers)
            assert missing_site.status_code == 404
            assert missing_revision.status_code == 404
            assert missing_site.json()["detail"]["codigo"] == "RECURSO_NO_ENCONTRADO"
            assert missing_revision.json()["detail"]["codigo"] == "RECURSO_NO_ENCONTRADO"

    run(scenario())


def test_api2_service_token_configuration_and_openapi(api2_token) -> None:
    with pytest.raises(ValueError, match="API2_SERVICE_TOKEN debe estar configurado en produccion"):
        Settings(
            _env_file=None,
            app_environment="production",
            cookie_secure=True,
            api2_service_token=None,
        )
    with pytest.raises(ValueError, match="API2_SERVICE_TOKEN debe ser un token opaco"):
        Settings(_env_file=None, api2_service_token="short")
    production = Settings(
        _env_file=None,
        app_environment="production",
        cookie_secure=True,
        api2_service_token=API2_TEST_TOKEN,
    )
    assert API2_TEST_TOKEN not in repr(production)

    schema = app.openapi()
    operation = schema["paths"]["/sitios/{sitio_id}/revisiones/{revision}/exportacion"]["get"]
    assert operation["security"] == [{"API2ServiceBearer": []}]
    assert {"200", "401", "403", "404", "422"} <= set(operation["responses"])
    assert all(parameter["in"] != "cookie" for parameter in operation["parameters"])


def test_export_rejects_all_requests_when_api2_token_is_unconfigured(monkeypatch, export_fixture) -> None:
    monkeypatch.setenv("API2_SERVICE_TOKEN", "")
    get_settings.cache_clear()
    _, _, site, _, _ = export_fixture()

    async def scenario() -> None:
        async with await new_client() as client:
            response = await client.get(
                f"/sitios/{site.sitio_id}/revisiones/1/exportacion", headers=service_headers()
            )
            assert_invalid_credential(response)

    try:
        run(scenario())
    finally:
        get_settings.cache_clear()
