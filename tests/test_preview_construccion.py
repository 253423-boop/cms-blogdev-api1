import asyncio
from datetime import datetime, timedelta, timezone
from tempfile import SpooledTemporaryFile
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.controllers import preview as preview_routes
from app.core.config import get_settings
from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.main import create_app
from app.models import EntregaPendiente, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario
from app.integrations.api2_preview import PreviewUpstreamError
from app.integrations import api2_preview
from app.services.preview import create_preview_token


API2_TOKEN = "a" * 43
PREVIEW_SECRET = "b" * 43
ORIGIN = "https://admin.test"
PREVIEW_ORIGIN = "https://preview.test"
SHA256 = "a" * 64


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def preview_app(monkeypatch):
    monkeypatch.setenv("API2_BASE_URL", "https://api2.test")
    monkeypatch.setenv("API2_OUTBOUND_SERVICE_TOKEN", API2_TOKEN)
    monkeypatch.setenv("PREVIEW_ORIGIN", PREVIEW_ORIGIN)
    monkeypatch.setenv("PREVIEW_TOKEN_SECRET", PREVIEW_SECRET)
    monkeypatch.setenv("PREVIEW_TOKEN_TTL_SECONDS", "900")
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


@pytest.fixture
def generated_construction():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def create(state: str = "GENERADA", artifact: str | None = "artifact-preview"):
        user = Usuario(usuario_id=uuid4(), email=f"preview-{uuid4()}@example.test", password_hash=PasswordHasher().hash("Preview-password-42"), activo=True)
        site = Sitio(sitio_id=uuid4(), slug=f"preview-{uuid4()}", nombre="Preview", editorial_habilitado=True, revision_actual=1)
        request = SolicitudConstruccion(
            solicitud_id=uuid4(), sitio_id=site.sitio_id, revision_sitio=1, solicitada_por=user.usuario_id,
            clave_idempotencia=uuid4(), huella_peticion=SHA256, estado=state,
            artefacto_id=artifact if state == "GENERADA" else None,
            checksum_artefacto=SHA256 if state == "GENERADA" else None,
        )
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([
                    user, site,
                    RevisionSitio(sitio_id=site.sitio_id, revision_sitio=1, snapshot_publico={"sitio": {"slug": site.slug}}, checksum_snapshot=SHA256, motivo="preview"),
                    request, EntregaPendiente(tipo="CONSTRUIR", referencia_id=request.solicitud_id),
                ])
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return user, request

    yield create
    with get_engine().begin() as connection:
        request_ids = select(SolicitudConstruccion.solicitud_id).where(SolicitudConstruccion.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))


async def login(client: httpx.AsyncClient, user: Usuario) -> str:
    response = await client.post("/auth/login", json={"email": user.email, "password": "Preview-password-42"}, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    return response.headers[CSRF_HEADER_NAME]


def test_preview_access_requires_generated_construction_and_is_read_only(preview_app, generated_construction):
    user, generated = generated_construction()
    incompatible = [generated_construction(state)[1] for state in ("PENDIENTE", "EN_PROCESO", "FALLIDA")]

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=preview_app)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.test") as client:
            csrf = await login(client, user)
            before = (generated.estado, generated.artefacto_id, generated.checksum_artefacto)
            response = await client.post(f"/construcciones/{generated.solicitud_id}/acceso-preview", headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf})
            assert response.status_code == 200
            assert set(response.json()) == {"url_preview", "vence_en"}
            assert response.json()["url_preview"].startswith(f"{PREVIEW_ORIGIN}/acceso/")
            assert response.json()["vence_en"].endswith("Z")
            expires = datetime.fromisoformat(response.json()["vence_en"].replace("Z", "+00:00"))
            assert 895 <= (expires - datetime.now(timezone.utc)).total_seconds() <= 900
            for construction in incompatible:
                assert (await client.post(f"/construcciones/{construction.solicitud_id}/acceso-preview", headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf})).status_code == 409
            assert (await client.post(f"/construcciones/{uuid4()}/acceso-preview", headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf})).status_code == 404
        with Session(get_engine()) as session:
            stored = session.get(SolicitudConstruccion, generated.solicitud_id)
            assert stored is not None
            assert (stored.estado, stored.artefacto_id, stored.checksum_artefacto) == before

    run(scenario())


def test_preview_endpoint_enforces_browser_security(preview_app, generated_construction):
    user, request = generated_construction()

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=preview_app), base_url="https://api.test") as client:
            assert (await client.post(f"/construcciones/{request.solicitud_id}/acceso-preview", headers={"Origin": ORIGIN})).status_code == 401
            csrf = await login(client, user)
            assert (await client.post(f"/construcciones/{request.solicitud_id}/acceso-preview", headers={"Origin": ORIGIN})).status_code == 403
            assert (await client.post(f"/construcciones/{request.solicitud_id}/acceso-preview", headers={"Origin": "https://bad.test", CSRF_HEADER_NAME: csrf})).status_code == 403
            invalid_body = await client.post(f"/construcciones/{request.solicitud_id}/acceso-preview", json={"unexpected": True}, headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf})
            assert invalid_body.status_code == 422
            assert invalid_body.json()["detail"]["codigo"] == "VALIDACION_INVALIDA"

    run(scenario())


def test_preview_host_redirects_to_clean_url_and_proxies_resources(preview_app, generated_construction, monkeypatch):
    _, request = generated_construction()
    seen: list[tuple[str, str]] = []

    async def fake_fetch(*, settings, artefacto_id, resource_path):
        seen.append((artefacto_id, resource_path))
        content = {"index.html": (b"<html>ok</html>", "text/html"), "assets/site.css": (b"body{}", "text/css"), "publicaciones/demo/index.html": (b"demo", "text/html")}[resource_path]
        file = SpooledTemporaryFile(max_size=1, mode="w+b")
        file.write(content[0]); file.seek(0)
        return file, content[1], len(content[0])

    monkeypatch.setattr(preview_routes, "fetch_preview_resource", fake_fetch)
    token, _ = create_preview_token(solicitud_id=request.solicitud_id, artefacto_id="artifact-preview", now=datetime.now(timezone.utc), settings=get_settings())

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=preview_app), base_url=PREVIEW_ORIGIN, follow_redirects=False) as client:
            access = await client.get(f"/acceso/{token}")
            assert access.status_code == 303 and access.headers["location"] == "/"
            cookie = access.headers["set-cookie"]
            assert "HttpOnly" in cookie and "Domain=" not in cookie and "Path=/" in cookie
            root = await client.get("/")
            nested = await client.get("/publicaciones/demo/")
            css = await client.get("/assets/site.css")
            assert (root.status_code, root.text) == (200, "<html>ok</html>")
            assert (nested.status_code, nested.text) == (200, "demo")
            assert css.headers["content-type"].startswith("text/css")
            assert root.headers["cache-control"] == "no-store, private"
            assert "noindex" in root.headers["x-robots-tag"]
            assert "frame-ancestors https://admin.test" in root.headers["content-security-policy"]
        assert seen == [("artifact-preview", "index.html"), ("artifact-preview", "publicaciones/demo/index.html"), ("artifact-preview", "assets/site.css")]

    run(scenario())


def test_api2_preview_client_uses_private_contract(preview_app, monkeypatch):
    requests: list[httpx.Request] = []
    client_options: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"body{}", headers={"Content-Type": "text/css"})

    def mock_client(**kwargs):
        client_options.update(kwargs)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(api2_preview, "create_api2_client", mock_client)

    async def scenario() -> None:
        file, content_type, size = await api2_preview.fetch_preview_resource(
            settings=get_settings(), artefacto_id="artifact-preview", resource_path="assets/site.css"
        )
        try:
            assert file.read() == b"body{}"
        finally:
            file.close()
        assert content_type == "text/css" and size == 6

    run(scenario())
    assert requests[0].url == "https://api2.test/artefactos/artifact-preview/assets/site.css"
    assert requests[0].headers["authorization"] == f"Bearer {API2_TOKEN}"
    assert client_options["trust_env"] is False
    assert client_options["follow_redirects"] is False
    timeout = client_options["timeout"]
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == 5 and timeout.read == 15


def test_preview_rejects_bad_tokens_wrong_host_and_traversal(preview_app, generated_construction):
    _, request = generated_construction()
    token, _ = create_preview_token(solicitud_id=request.solicitud_id, artefacto_id="artifact-preview", now=datetime.now(timezone.utc), settings=get_settings())
    wrong_artifact, _ = create_preview_token(solicitud_id=request.solicitud_id, artefacto_id="other-artifact", now=datetime.now(timezone.utc), settings=get_settings())
    wrong_construction, _ = create_preview_token(solicitud_id=uuid4(), artefacto_id="artifact-preview", now=datetime.now(timezone.utc), settings=get_settings())

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=preview_app)
        async with httpx.AsyncClient(transport=transport, base_url=PREVIEW_ORIGIN) as preview_client:
            assert (await preview_client.get(f"/acceso/{token}x", follow_redirects=False)).status_code == 404
            assert (await preview_client.get(f"/acceso/{wrong_artifact}", follow_redirects=False)).status_code == 404
            assert (await preview_client.get(f"/acceso/{wrong_construction}", follow_redirects=False)).status_code == 404
            expired, _ = create_preview_token(solicitud_id=request.solicitud_id, artefacto_id="artifact-preview", now=datetime.now(timezone.utc) - timedelta(seconds=901), settings=get_settings())
            assert (await preview_client.get(f"/acceso/{expired}", follow_redirects=False)).status_code == 404
            assert (await preview_client.get("/assets/site.css")).status_code == 404
            assert (await preview_client.get(f"/acceso/{token}", follow_redirects=False)).status_code == 303
            assert (await preview_client.get("/%252e%252e/secret")).status_code == 404
            assert (await preview_client.get("/%2e%2e/secret")).status_code == 404
        async with httpx.AsyncClient(transport=transport, base_url="https://api.test") as api_client:
            assert (await api_client.get(f"/acceso/{token}", follow_redirects=False)).status_code == 404
        async with httpx.AsyncClient(transport=transport, base_url=PREVIEW_ORIGIN) as preview_client:
            assert (await preview_client.get(f"/construcciones/{request.solicitud_id}")).status_code == 404

    run(scenario())


@pytest.mark.parametrize("upstream_status,expected", [(404, 404), (401, 502), (500, 502), (503, 503), (504, 504)])
def test_preview_translates_upstream_failures(preview_app, generated_construction, monkeypatch, upstream_status, expected):
    _, request = generated_construction()

    async def failing_fetch(**kwargs):
        raise PreviewUpstreamError(upstream_status)

    monkeypatch.setattr(preview_routes, "fetch_preview_resource", failing_fetch)
    token, _ = create_preview_token(solicitud_id=request.solicitud_id, artefacto_id="artifact-preview", now=datetime.now(timezone.utc), settings=get_settings())

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=preview_app), base_url=PREVIEW_ORIGIN) as client:
            assert (await client.get(f"/acceso/{token}", follow_redirects=False)).status_code == 303
            response = await client.get("/assets/site.css")
            assert response.status_code == expected
            assert API2_TOKEN not in response.text and PREVIEW_SECRET not in response.text

    run(scenario())
