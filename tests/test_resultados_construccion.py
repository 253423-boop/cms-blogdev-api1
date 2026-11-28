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
from app.services.construcciones import register_construction_result
from app.services.errors import ConstructionResultConflictError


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
    yield
    get_settings.cache_clear()


@pytest.fixture
def construction_factory():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def create(*, state: str = "EN_PROCESO") -> tuple[Usuario, str, SolicitudConstruccion]:
        password = "Result-password-42"
        user = Usuario(usuario_id=uuid4(), email=f"result-{uuid4()}@example.test", password_hash=PasswordHasher().hash(password), activo=True)
        site = Sitio(sitio_id=uuid4(), slug=f"result-{uuid4()}", nombre="Sitio resultado", editorial_habilitado=True, revision_actual=1)
        request = SolicitudConstruccion(
            solicitud_id=uuid4(), sitio_id=site.sitio_id, revision_sitio=1, solicitada_por=user.usuario_id,
            clave_idempotencia=uuid4(), huella_peticion=SHA256, estado=state,
        )
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([
                    user, site,
                    RevisionSitio(sitio_id=site.sitio_id, revision_sitio=1, snapshot_publico={"sitio": {"slug": site.slug}}, checksum_snapshot=SHA256, motivo="resultado"),
                    request,
                    EntregaPendiente(tipo="CONSTRUIR", referencia_id=request.solicitud_id),
                ])
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return user, password, request

    yield create

    with get_engine().begin() as connection:
        order_ids = select(OrdenDespliegue.orden_id).where(OrdenDespliegue.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(order_ids)))
        connection.execute(delete(OrdenDespliegue).where(OrdenDespliegue.sitio_id.in_(site_ids)))
        request_ids = select(SolicitudConstruccion.solicitud_id).where(SolicitudConstruccion.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))


def headers(token: str = API2_TEST_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def generated_payload(request: SolicitudConstruccion, *, artifact: str = "artifact-1", checksum: str = SHA256) -> dict[str, object]:
    return {
        "sitio_id": str(request.sitio_id),
        "revision_sitio": request.revision_sitio,
        "estado": "GENERADA",
        "artefacto_id": artifact,
        "checksum_artefacto": checksum,
    }


def failed_payload(request: SolicitudConstruccion, *, error: str = "fallo controlado") -> dict[str, object]:
    return {"sitio_id": str(request.sitio_id), "revision_sitio": request.revision_sitio, "estado": "FALLIDA", "ultimo_error": error}


def assert_conflict(response: httpx.Response) -> None:
    assert response.status_code == 409
    assert response.json() == {"detail": {"codigo": "ESTADO_INVALIDO", "mensaje": "El resultado de construccion es incompatible con el estado actual."}}


def test_callback_authentication_and_session_separation(api2_token, construction_factory) -> None:
    user, password, request = construction_factory()
    path = f"/interno/construcciones/{request.solicitud_id}/resultado"

    async def scenario() -> None:
        async with await new_client() as client:
            for auth in ({}, headers("b" * 43), {"Authorization": "Bearer"}, {"Authorization": "Basic no"}):
                response = await client.post(path, json=generated_payload(request), headers=auth)
                assert response.status_code == 401
                assert response.json()["detail"]["codigo"] == "CREDENCIAL_SERVICIO_INVALIDA"
        async with await new_client() as admin:
            login = await admin.post("/auth/login", json={"email": user.email, "password": password}, headers={"Origin": ORIGIN})
            assert login.status_code == 200 and CSRF_HEADER_NAME in login.headers
            assert (await admin.post(path, json=generated_payload(request))).status_code == 401
            assert (await admin.post(path, json=generated_payload(request), headers=headers("b" * 43))).status_code == 401
            valid = await admin.post(path, json=generated_payload(request), headers=headers())
            assert valid.status_code == 200
            assert valid.headers.get_list("set-cookie") == []

    run(scenario())


def test_terminal_transitions_idempotency_and_invariants(api2_token, construction_factory) -> None:
    _, _, generated = construction_factory()
    _, _, failed = construction_factory()
    _, _, pending = construction_factory(state="PENDIENTE")

    async def scenario() -> None:
        async with await new_client() as client:
            generated_path = f"/interno/construcciones/{generated.solicitud_id}/resultado"
            first = await client.post(generated_path, json=generated_payload(generated), headers=headers())
            assert first.status_code == 200 and first.json()["estado"] == "GENERADA"
            with Session(get_engine()) as session:
                stored = session.get(SolicitudConstruccion, generated.solicitud_id)
                assert stored is not None
                updated_at = stored.actualizada_en
                delivery_before = session.scalar(select(EntregaPendiente).where(EntregaPendiente.referencia_id == generated.solicitud_id))
                assert delivery_before is not None
                assert delivery_before.estado_entrega == "ENTREGADA"
                delivery_state = (delivery_before.estado_entrega, delivery_before.intentos_envio, delivery_before.ultimo_error)
            repeated = await client.post(generated_path, json=generated_payload(generated), headers=headers())
            assert repeated.status_code == 200
            with Session(get_engine()) as session:
                stored = session.get(SolicitudConstruccion, generated.solicitud_id)
                delivery = session.scalar(select(EntregaPendiente).where(EntregaPendiente.referencia_id == generated.solicitud_id))
                assert stored is not None and delivery is not None
                assert stored.actualizada_en == updated_at
                assert (delivery.estado_entrega, delivery.intentos_envio, delivery.ultimo_error) == delivery_state
            assert_conflict(await client.post(generated_path, json=generated_payload(generated, artifact="artifact-2"), headers=headers()))
            assert_conflict(await client.post(generated_path, json=failed_payload(generated, error="fallo"), headers=headers()))

            failed_path = f"/interno/construcciones/{failed.solicitud_id}/resultado"
            failed_result = failed_payload(failed)
            assert (await client.post(failed_path, json=failed_result, headers=headers())).status_code == 200
            assert (await client.post(failed_path, json=failed_result, headers=headers())).status_code == 200
            assert_conflict(await client.post(failed_path, json=generated_payload(failed), headers=headers()))
            assert_conflict(await client.post(f"/interno/construcciones/{pending.solicitud_id}/resultado", json=generated_payload(pending), headers=headers()))

    run(scenario())


def test_callback_validation_and_not_found(api2_token, construction_factory) -> None:
    _, _, request = construction_factory()
    path = f"/interno/construcciones/{request.solicitud_id}/resultado"

    async def scenario() -> None:
        async with await new_client() as client:
            invalid_payloads = [
                {"sitio_id": str(request.sitio_id), "revision_sitio": 1, "estado": "EN_PROCESO"},
                {"sitio_id": str(request.sitio_id), "revision_sitio": 1, "estado": "GENERADA"},
                {**generated_payload(request), "artefacto_id": " "},
                {**generated_payload(request), "checksum_artefacto": "A" * 64},
                {**failed_payload(request), "artefacto_id": "artifact"}, {**failed_payload(request), "checksum_artefacto": SHA256},
                {**failed_payload(request), "ultimo_error": " "}, {**failed_payload(request), "ultimo_error": "x" * 1001},
            ]
            for payload in invalid_payloads:
                assert (await client.post(path, json=payload, headers=headers())).status_code == 422
            assert (await client.post("/interno/construcciones/not-a-uuid/resultado", json=generated_payload(request), headers=headers())).status_code == 422
            assert (await client.post(f"/interno/construcciones/{uuid4()}/resultado", json=generated_payload(request), headers=headers())).status_code == 404
            mismatch = await client.post(path, json={**generated_payload(request), "sitio_id": str(uuid4())}, headers=headers())
            assert mismatch.status_code == 409
            assert mismatch.json()["detail"]["codigo"] == "ESTADO_INVALIDO"

    run(scenario())


def test_concurrent_callbacks_are_serialized(construction_factory) -> None:
    _, _, request = construction_factory()
    start = threading.Event()
    outcomes: queue.Queue[str] = queue.Queue()

    def callback(artifact: str) -> None:
        try:
            assert start.wait(timeout=10)
            with Session(get_engine()) as session:
                with session.begin():
                    _, changed = register_construction_result(session, solicitud_id=request.solicitud_id, estado="GENERADA", artefacto_id=artifact, checksum_artefacto=SHA256, ultimo_error=None)
            outcomes.put("changed" if changed else "noop")
        except ConstructionResultConflictError:
            outcomes.put("conflict")

    first = threading.Thread(target=callback, args=("artifact-1",), daemon=True)
    second = threading.Thread(target=callback, args=("artifact-2",), daemon=True)
    first.start(); second.start(); start.set()
    first.join(timeout=10); second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    assert sorted(outcomes.queue) == ["changed", "conflict"]
    with Session(get_engine()) as session:
        stored = session.get(SolicitudConstruccion, request.solicitud_id)
        assert stored is not None and stored.estado == "GENERADA"


def test_concurrent_identical_callbacks_are_idempotent(construction_factory) -> None:
    _, _, request = construction_factory()
    start = threading.Event()
    outcomes: queue.Queue[bool] = queue.Queue()

    def callback() -> None:
        assert start.wait(timeout=10)
        with Session(get_engine()) as session:
            with session.begin():
                _, changed = register_construction_result(
                    session,
                    solicitud_id=request.solicitud_id,
                    estado="GENERADA",
                    artefacto_id="artifact-1",
                    checksum_artefacto=SHA256,
                    ultimo_error=None,
                )
        outcomes.put(changed)

    first = threading.Thread(target=callback, daemon=True)
    second = threading.Thread(target=callback, daemon=True)
    first.start(); second.start(); start.set()
    first.join(timeout=10); second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    assert sorted(outcomes.queue) == [False, True]
