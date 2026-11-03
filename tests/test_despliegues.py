import asyncio
import queue
import threading
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.main import app
from app.models import EntregaPendiente, OrdenDespliegue, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario
from app.services import despliegues as deployment_service
from app.services.despliegues import request_deployment
from app.services.errors import ConflictError, DeploymentInProgressError, DeploymentResultConflictError


API2_TOKEN = "a" * 43
ORIGIN = "https://admin.test"
SHA256 = "a" * 64


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")


@pytest.fixture
def api2_token(monkeypatch):
    monkeypatch.setenv("API2_SERVICE_TOKEN", API2_TOKEN)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def deployment_factory():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def create(*, state: str = "GENERADA", revision: int = 1, request_revision: int | None = None, artifact: str | None = "artifact-1", checksum: str | None = SHA256):
        request_revision = revision if request_revision is None else request_revision
        user = Usuario(usuario_id=uuid4(), email=f"deployment-{uuid4()}@example.test", password_hash=PasswordHasher().hash("Deployment-password-42"), activo=True)
        site = Sitio(sitio_id=uuid4(), slug=f"deployment-{uuid4()}", nombre="Despliegue", editorial_habilitado=True, revision_actual=revision)
        request = SolicitudConstruccion(
            solicitud_id=uuid4(), sitio_id=site.sitio_id, revision_sitio=request_revision, solicitada_por=user.usuario_id,
            clave_idempotencia=uuid4(), huella_peticion=SHA256, estado=state,
            artefacto_id=artifact if state == "GENERADA" else None,
            checksum_artefacto=checksum if state == "GENERADA" else None,
        )
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([
                    user, site,
                    RevisionSitio(sitio_id=site.sitio_id, revision_sitio=request_revision, snapshot_publico={"sitio": {"slug": site.slug}}, checksum_snapshot=SHA256, motivo="despliegue"),
                    request,
                ])
                if revision != request_revision:
                    session.add(RevisionSitio(sitio_id=site.sitio_id, revision_sitio=revision, snapshot_publico={"sitio": {"slug": site.slug, "version": revision}}, checksum_snapshot="b" * 64, motivo="vigente"))
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return user, site, request

    yield create
    with get_engine().begin() as connection:
        order_ids = select(OrdenDespliegue.orden_id).where(OrdenDespliegue.sitio_id.in_(site_ids))
        request_ids = select(SolicitudConstruccion.solicitud_id).where(SolicitudConstruccion.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(order_ids)))
        connection.execute(delete(OrdenDespliegue).where(OrdenDespliegue.sitio_id.in_(site_ids)))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))


async def authenticate(client: httpx.AsyncClient, user: Usuario) -> str:
    response = await client.post("/auth/login", json={"email": user.email, "password": "Deployment-password-42"}, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    return response.headers[CSRF_HEADER_NAME]


def deployment_headers(csrf: str, key: UUID) -> dict[str, str]:
    return {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf, "Idempotency-Key": str(key)}


def service_headers(token: str = API2_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def deployment_result_payload(
    request: SolicitudConstruccion,
    site: Sitio,
    *,
    state: str = "DESPLEGADA",
    artifact: str = "artifact-1",
    destination: str = "https://public.example.test",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "solicitud_id": str(request.solicitud_id),
        "sitio_id": str(site.sitio_id),
        "revision_sitio": request.revision_sitio,
        "artefacto_id": artifact,
        "estado": state,
    }
    if state == "DESPLEGADA":
        payload.update({"despliegue_externo_id": "vercel-1", "estado_vercel": "READY", "destino_activado": destination})
    else:
        payload["ultimo_error"] = "fallo confirmado"
    return payload


def test_create_deployment_is_atomic_idempotent_and_queryable(deployment_factory) -> None:
    user, site, request = deployment_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user)
            key = uuid4()
            path = f"/sitios/{site.sitio_id}/despliegues"
            payload = {"solicitud_id": str(request.solicitud_id), "revision_sitio": 1}
            created = await client.post(path, json=payload, headers=deployment_headers(csrf, key))
            assert created.status_code == 202 and created.json()["estado"] == "PENDIENTE"
            order_id = UUID(created.json()["orden_id"])
            repeated = await client.post(path, json=payload, headers=deployment_headers(csrf, key))
            assert repeated.status_code == 200 and repeated.json() == created.json()
            assert (await client.get(f"/despliegues/{order_id}")).json() == created.json()
            conflict = await client.post(path, json={"solicitud_id": str(request.solicitud_id), "revision_sitio": 0}, headers=deployment_headers(csrf, key))
            assert conflict.status_code == 409 and conflict.json()["detail"]["codigo"] == "RECURSO_DUPLICADO"
        with Session(get_engine()) as session:
            stored_site = session.get(Sitio, site.sitio_id)
            order = session.get(OrdenDespliegue, order_id)
            delivery = session.scalar(select(EntregaPendiente).where(EntregaPendiente.tipo == "DESPLEGAR", EntregaPendiente.referencia_id == order_id))
            assert stored_site is not None and stored_site.despliegue_bloqueado_por == order_id
            assert order is not None and delivery is not None and delivery.estado_entrega == "PENDIENTE"

    run(scenario())


@pytest.mark.parametrize("state", ["PENDIENTE", "EN_PROCESO", "FALLIDA"])
def test_create_deployment_rejects_non_generated_construction(deployment_factory, state) -> None:
    user, site, request = deployment_factory(state=state)

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user)
            response = await client.post(f"/sitios/{site.sitio_id}/despliegues", json={"solicitud_id": str(request.solicitud_id), "revision_sitio": 1}, headers=deployment_headers(csrf, uuid4()))
            assert response.status_code == 409 and response.json()["detail"]["codigo"] == "ESTADO_INVALIDO"

    run(scenario())


def test_deployment_validation_security_and_stale_revision(deployment_factory) -> None:
    user, site, request = deployment_factory()
    _, _, stale = deployment_factory(revision=2, request_revision=1)

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user)
            path = f"/sitios/{site.sitio_id}/despliegues"
            assert (await client.post(path, json={"solicitud_id": str(request.solicitud_id), "revision_sitio": 1}, headers={"Origin": ORIGIN, "Idempotency-Key": str(uuid4())})).status_code == 403
            assert (await client.post(path, json={"solicitud_id": str(request.solicitud_id), "revision_sitio": 1}, headers={"Origin": "https://bad.test", CSRF_HEADER_NAME: csrf, "Idempotency-Key": str(uuid4())})).status_code == 403
            assert (await client.post(path, json={"solicitud_id": str(request.solicitud_id), "revision_sitio": 1}, headers=deployment_headers(csrf, uuid4()))).status_code == 202
            stale_response = await client.post(f"/sitios/{stale.sitio_id}/despliegues", json={"solicitud_id": str(stale.solicitud_id), "revision_sitio": 1}, headers=deployment_headers(csrf, uuid4()))
            assert stale_response.status_code == 409 and stale_response.json()["detail"]["codigo"] == "REVISION_OBSOLETA"
            assert (await client.get("/despliegues/not-a-uuid")).status_code == 422
            assert (await client.get(f"/despliegues/{uuid4()}")).status_code == 404

    run(scenario())


def test_deployment_outbox_failure_rolls_back_order_and_lock(deployment_factory, monkeypatch) -> None:
    user, site, request = deployment_factory()

    def fail_delivery(*args, **kwargs):
        raise RuntimeError("fallo inducido de outbox")

    monkeypatch.setattr(deployment_service, "EntregaPendiente", fail_delivery)
    with pytest.raises(RuntimeError, match="fallo inducido"):
        with Session(get_engine()) as session:
            with session.begin():
                request_deployment(session, sitio_id=site.sitio_id, solicitud_id=request.solicitud_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=uuid4())
    with Session(get_engine()) as session:
        stored_site = session.get(Sitio, site.sitio_id)
        assert stored_site is not None and stored_site.despliegue_bloqueado_por is None
        assert session.scalar(select(OrdenDespliegue).where(OrdenDespliegue.sitio_id == site.sitio_id)) is None


def test_deployment_authorization_and_terminal_callback(api2_token, deployment_factory) -> None:
    user, site, request = deployment_factory()
    order_id = uuid4()
    with Session(get_engine()) as session:
        with session.begin():
            order = OrdenDespliegue(orden_id=order_id, solicitud_id=request.solicitud_id, sitio_id=site.sitio_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=uuid4(), huella_peticion=SHA256, estado="EN_PROCESO")
            session.add(order)
            stored_site = session.get(Sitio, site.sitio_id)
            assert stored_site is not None
            stored_site.despliegue_bloqueado_por = order_id
            stored_site.url_publica = "https://public.example.test"

    async def scenario() -> None:
        async with await new_client() as client:
            auth_path = f"/interno/despliegues/{order_id}/autorizacion"
            assert (await client.get(auth_path)).status_code == 401
            authorization = await client.get(auth_path, headers=service_headers())
            assert authorization.status_code == 200
            assert authorization.json() == {"orden_id": str(order_id), "sitio_id": str(site.sitio_id), "revision_sitio": 1, "artefacto_id": "artifact-1", "autorizado": True}
            result_path = f"/interno/despliegues/{order_id}/resultado"
            payload = deployment_result_payload(request, site)
            wrong_artifact = await client.post(result_path, json=deployment_result_payload(request, site, artifact="artifact-2"), headers=service_headers())
            assert wrong_artifact.status_code == 409 and wrong_artifact.json()["detail"]["codigo"] == "ESTADO_INVALIDO"
            wrong_destination = await client.post(result_path, json=deployment_result_payload(request, site, destination="https://other.example.test"), headers=service_headers())
            assert wrong_destination.status_code == 409 and wrong_destination.json()["detail"]["codigo"] == "ESTADO_INVALIDO"
            assert (await client.post(result_path, json=payload, headers=service_headers())).status_code == 200
            assert (await client.post(result_path, json=payload, headers=service_headers())).status_code == 200
            contradictory = await client.post(result_path, json=deployment_result_payload(request, site, state="FALLIDA"), headers=service_headers())
            assert contradictory.status_code == 409 and contradictory.json()["detail"]["codigo"] == "ESTADO_INVALIDO"
        with Session(get_engine()) as session:
            stored_site = session.get(Sitio, site.sitio_id)
            assert stored_site is not None and stored_site.despliegue_bloqueado_por is None

    run(scenario())


def test_pending_callback_is_rejected_and_keeps_lock(api2_token, deployment_factory) -> None:
    user, site, request = deployment_factory()
    order_id = uuid4()
    with Session(get_engine()) as session:
        with session.begin():
            session.add(OrdenDespliegue(orden_id=order_id, solicitud_id=request.solicitud_id, sitio_id=site.sitio_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=uuid4(), huella_peticion=SHA256, estado="PENDIENTE"))
            stored_site = session.get(Sitio, site.sitio_id)
            assert stored_site is not None
            stored_site.despliegue_bloqueado_por = order_id

    async def scenario() -> None:
        async with await new_client() as client:
            response = await client.post(f"/interno/despliegues/{order_id}/resultado", json=deployment_result_payload(request, site, state="FALLIDA"), headers=service_headers())
            assert response.status_code == 409

    run(scenario())
    with Session(get_engine()) as session:
        assert session.get(Sitio, site.sitio_id).despliegue_bloqueado_por == order_id


def test_failed_callback_and_incompatible_authorization(api2_token, deployment_factory) -> None:
    user, site, request = deployment_factory()
    order_id = uuid4()
    with Session(get_engine()) as session:
        with session.begin():
            session.add(OrdenDespliegue(orden_id=order_id, solicitud_id=request.solicitud_id, sitio_id=site.sitio_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=uuid4(), huella_peticion=SHA256, estado="EN_PROCESO"))
            stored_site = session.get(Sitio, site.sitio_id)
            assert stored_site is not None
            stored_site.despliegue_bloqueado_por = uuid4()

    async def scenario() -> None:
        async with await new_client() as client:
            authorization = await client.get(f"/interno/despliegues/{order_id}/autorizacion", headers=service_headers())
            assert authorization.status_code == 200 and authorization.json()["autorizado"] is False
            result = await client.post(f"/interno/despliegues/{order_id}/resultado", json=deployment_result_payload(request, site, state="FALLIDA"), headers=service_headers())
            assert result.status_code == 200 and result.json()["estado"] == "FALLIDA"

    run(scenario())
    with Session(get_engine()) as session:
        stored_site = session.get(Sitio, site.sitio_id)
        assert stored_site is not None and stored_site.despliegue_bloqueado_por is not None


def test_deployment_cors_and_openapi_contract() -> None:
    schema = app.openapi()
    creation = schema["paths"]["/sitios/{sitio_id}/despliegues"]["post"]
    lookup = schema["paths"]["/despliegues/{orden_id}"]["get"]
    authorization = schema["paths"]["/interno/despliegues/{orden_id}/autorizacion"]["get"]
    callback = schema["paths"]["/interno/despliegues/{orden_id}/resultado"]["post"]
    assert {"200", "202", "401", "403", "404", "409", "422"} <= set(creation["responses"])
    assert {"200", "401", "404", "422"} <= set(lookup["responses"])
    assert authorization["security"] == [{"API2ServiceBearer": []}]
    assert callback["security"] == [{"API2ServiceBearer": []}]

    async def scenario() -> None:
        async with await new_client() as client:
            response = await client.options("/sitios/example/despliegues", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "Content-Type, X-CSRF-Token, Idempotency-Key"})
            assert response.status_code == 200
            assert "idempotency-key" in response.headers["access-control-allow-headers"].casefold()

    run(scenario())


def test_concurrent_deployment_requests_are_idempotent(deployment_factory) -> None:
    user, site, request = deployment_factory()
    start = threading.Event()
    results: queue.Queue[tuple[UUID, bool]] = queue.Queue()
    failures: queue.Queue[BaseException] = queue.Queue()
    key = uuid4()

    def create() -> None:
        try:
            assert start.wait(timeout=10)
            with Session(get_engine()) as session:
                with session.begin():
                    order, created = request_deployment(session, sitio_id=site.sitio_id, solicitud_id=request.solicitud_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=key)
                    order_id = order.orden_id
                results.put((order_id, created))
        except BaseException as error:
            failures.put(error)

    first = threading.Thread(target=create, daemon=True)
    second = threading.Thread(target=create, daemon=True)
    first.start(); second.start(); start.set()
    first.join(timeout=10); second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    if not failures.empty():
        raise failures.get()
    assert sorted(created for _, created in results.queue) == [False, True]
    assert len({order_id for order_id, _ in results.queue}) == 1


def test_concurrent_deployment_requests_with_different_keys_allow_one_active_order(deployment_factory) -> None:
    user, site, request = deployment_factory()
    start = threading.Event()
    outcomes: queue.Queue[str] = queue.Queue()

    def create() -> None:
        try:
            assert start.wait(timeout=10)
            with Session(get_engine()) as session:
                with session.begin():
                    request_deployment(session, sitio_id=site.sitio_id, solicitud_id=request.solicitud_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=uuid4())
            outcomes.put("created")
        except DeploymentInProgressError:
            outcomes.put("conflict")
        except Exception as error:
            outcomes.put(type(error).__name__)

    first = threading.Thread(target=create, daemon=True)
    second = threading.Thread(target=create, daemon=True)
    first.start(); second.start(); start.set()
    first.join(timeout=10); second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    assert sorted(outcomes.queue) == ["conflict", "created"]
