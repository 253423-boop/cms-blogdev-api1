from datetime import datetime, timedelta, timezone
import json
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import get_engine, get_session_factory
from app.models import EntregaPendiente, OrdenDespliegue, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario
from app.services.api2_dispatch import API2DispatchClient
from app.services.outbox import (
    OutboxClaimLostError,
    OutboxRemoteGenerationMissingError,
    claim_pending_deliveries,
    prepare_claimed_reconciliation,
    process_claimed_reconciliation,
)


SHA256 = "a" * 64
TOKEN = "b" * 43


@pytest.fixture
def reconciliation_resources():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def create(*, deployment: bool = False):
        user = Usuario(usuario_id=uuid4(), email=f"reconcile-{uuid4()}@example.test", password_hash=PasswordHasher().hash("Reconcile-password-42"), activo=True)
        site = Sitio(sitio_id=uuid4(), slug=f"reconcile-{uuid4()}", nombre="Reconciliacion", url_publica="https://public.example.test", editorial_habilitado=True, revision_actual=1)
        request = SolicitudConstruccion(solicitud_id=uuid4(), sitio_id=site.sitio_id, revision_sitio=1, solicitada_por=user.usuario_id, clave_idempotencia=uuid4(), huella_peticion=SHA256, estado="GENERADA" if deployment else "PENDIENTE", artefacto_id="artifact-source" if deployment else None, checksum_artefacto=SHA256 if deployment else None)
        delivery = EntregaPendiente(entrega_id=uuid4(), tipo="DESPLEGAR" if deployment else "CONSTRUIR", referencia_id=uuid4() if deployment else request.solicitud_id, proximo_envio_en=datetime.now(timezone.utc))
        order = None
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([user, site, RevisionSitio(sitio_id=site.sitio_id, revision_sitio=1, snapshot_publico={"sitio": {"slug": site.slug}}, checksum_snapshot=SHA256, motivo="reconcile"), request])
                session.flush()
                if deployment:
                    order = OrdenDespliegue(orden_id=delivery.referencia_id, solicitud_id=request.solicitud_id, sitio_id=site.sitio_id, revision_sitio=1, autorizada_por=user.usuario_id, clave_idempotencia=uuid4(), huella_peticion=SHA256, estado="PENDIENTE")
                    site.despliegue_bloqueado_por = order.orden_id
                    session.add(order)
                session.add(delivery)
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return request, order, delivery, site

    yield create

    with get_engine().begin() as connection:
        request_ids = select(SolicitudConstruccion.solicitud_id).where(SolicitudConstruccion.sitio_id.in_(site_ids))
        order_ids = select(OrdenDespliegue.orden_id).where(OrdenDespliegue.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(order_ids)))
        connection.execute(delete(OrdenDespliegue).where(OrdenDespliegue.sitio_id.in_(site_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))


def claim(delivery_id: UUID, now: datetime):
    with Session(get_engine()) as session:
        with session.begin():
            claims = claim_pending_deliveries(session, worker_id=uuid4(), lease_seconds=60, batch_size=10, now=now)
    return next(item for item in claims if item.entrega_id == delivery_id)


def client(handler) -> API2DispatchClient:
    return API2DispatchClient(settings=Settings(api2_base_url="https://api2.test", api2_outbound_service_token=TOKEN, outbox_http_timeout_seconds=2), transport=httpx.MockTransport(handler))


def generation_status(request: SolicitudConstruccion, *, state: str, artifact: str | None = None, checksum: str | None = None, error: str | None = None) -> dict[str, object]:
    return {
        "solicitud_id": str(request.solicitud_id),
        "sitio_id": str(request.sitio_id),
        "revision_sitio": request.revision_sitio,
        "estado": state,
        "artefacto_id": artifact,
        "checksum_artefacto": checksum,
        "ultimo_error": error,
    }


def deployment_status(order: OrdenDespliegue, request: SolicitudConstruccion, site: Sitio, *, state: str, artifact: str = "artifact-source", destination: str = "https://public.example.test", error: str | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "orden_id": str(order.orden_id),
        "solicitud_id": str(request.solicitud_id),
        "sitio_id": str(site.sitio_id),
        "revision_sitio": order.revision_sitio,
        "artefacto_id": artifact,
        "estado": state,
        "ultimo_error": error,
    }
    if state == "DESPLEGADA":
        payload.update({"despliegue_externo_id": "external-1", "estado_vercel": "READY", "destino_activado": destination})
    return payload


@pytest.mark.parametrize("remote_state", ["PENDIENTE", "EN_PROCESO"])
def test_known_generation_is_not_resent_and_completes_outbox(reconciliation_resources, remote_state: str) -> None:
    request, _, delivery, _ = reconciliation_resources()
    now = datetime.now(timezone.utc)
    seen: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        seen.append(http_request)
        return httpx.Response(200, json=generation_status(request, state=remote_state), request=http_request)

    api2 = client(handler)
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is True
    api2.close()
    assert [(item.method, item.url.path) for item in seen] == [("GET", f"/generaciones/{request.solicitud_id}")]
    with Session(get_engine()) as session:
        assert session.get(SolicitudConstruccion, request.solicitud_id).estado == "EN_PROCESO"
        assert session.get(EntregaPendiente, delivery.entrega_id).estado_entrega == "ENTREGADA"
        assert session.get(EntregaPendiente, delivery.entrega_id).intentos_envio == 0


def test_terminal_generation_reconciliation_uses_callback_rules(reconciliation_resources) -> None:
    request, _, delivery, _ = reconciliation_resources()
    now = datetime.now(timezone.utc)
    api2 = client(lambda http_request: httpx.Response(200, json=generation_status(request, state="GENERADA", artifact="artifact-reconciled", checksum=SHA256), request=http_request))
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is True
    api2.close()
    with Session(get_engine()) as session:
        stored = session.get(SolicitudConstruccion, request.solicitud_id)
        assert stored.estado == "GENERADA" and stored.artefacto_id == "artifact-reconciled"
        assert session.get(EntregaPendiente, delivery.entrega_id).estado_entrega == "ENTREGADA"


@pytest.mark.parametrize("outcome", [409, 500, 502, 503, "timeout", "network", "malformed", "contradictory", "unknown"])
def test_uncertain_generation_response_is_not_resent_or_completed(reconciliation_resources, outcome: int | str) -> None:
    request, _, delivery, _ = reconciliation_resources()
    now = datetime.now(timezone.utc)
    calls: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        calls.append(http_request)
        if outcome == "timeout":
            raise httpx.ReadTimeout("timeout", request=http_request)
        if outcome == "network":
            raise httpx.ConnectError("network", request=http_request)
        if outcome == "malformed":
            return httpx.Response(200, json=generation_status(request, state="GENERADA", artifact="artifact"), request=http_request)
        if outcome == "contradictory":
            return httpx.Response(200, json={**generation_status(request, state="EN_PROCESO"), "solicitud_id": str(uuid4())}, request=http_request)
        if outcome == "unknown":
            return httpx.Response(200, json={**generation_status(request, state="EN_PROCESO"), "estado": "DESCONOCIDO"}, request=http_request)
        return httpx.Response(outcome, request=http_request)

    api2 = client(handler)
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is False
    api2.close()
    assert [(item.method, item.url.path) for item in calls] == [("GET", f"/generaciones/{request.solicitud_id}")]
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored.estado_entrega == "PENDIENTE" and stored.intentos_envio == 0 and stored.ultimo_error is not None
        assert session.get(SolicitudConstruccion, request.solicitud_id).estado == "PENDIENTE"


def test_missing_generation_is_reported_for_a_safe_idempotent_retry(reconciliation_resources) -> None:
    request, _, delivery, _ = reconciliation_resources()
    now = datetime.now(timezone.utc)
    calls: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        calls.append(http_request)
        return httpx.Response(404, request=http_request)

    api2 = client(handler)
    with pytest.raises(OutboxRemoteGenerationMissingError, match="API2_NO_ENCONTRADA"):
        process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now)
    api2.close()
    assert [(item.method, item.url.path) for item in calls] == [("GET", f"/generaciones/{request.solicitud_id}")]
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None
        assert stored.estado_entrega == "PENDIENTE" and stored.intentos_envio == 0 and stored.ultimo_error is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("sitio_id", lambda: str(uuid4())),
        ("revision_sitio", lambda: 2),
        ("solicitud_id", lambda: str(uuid4())),
        ("artefacto_id", lambda: None),
        ("checksum_artefacto", lambda: None),
    ],
)
def test_invalid_terminal_generation_correlation_or_evidence_is_not_applied(reconciliation_resources, field, value) -> None:
    request, _, delivery, _ = reconciliation_resources()
    now = datetime.now(timezone.utc)
    payload = generation_status(request, state="GENERADA", artifact="artifact-reconciled", checksum=SHA256)
    payload[field] = value()
    api2 = client(lambda http_request: httpx.Response(200, json=payload, request=http_request))
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is False
    api2.close()
    with Session(get_engine()) as session:
        stored = session.get(SolicitudConstruccion, request.solicitud_id)
        outbox = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored.estado == "PENDIENTE"
        assert outbox.estado_entrega == "PENDIENTE" and outbox.intentos_envio == 0


def test_terminal_deployment_reconciliation_releases_lock_only_with_valid_result(reconciliation_resources) -> None:
    request, order, delivery, site = reconciliation_resources(deployment=True)
    now = datetime.now(timezone.utc)
    api2 = client(lambda http_request: httpx.Response(200, json=deployment_status(order, request, site, state="DESPLEGADA"), request=http_request))
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is True
    api2.close()
    with Session(get_engine()) as session:
        assert session.get(OrdenDespliegue, order.orden_id).estado == "DESPLEGADA"
        assert session.get(EntregaPendiente, delivery.entrega_id).estado_entrega == "ENTREGADA"
        assert session.get(Sitio, site.sitio_id).despliegue_bloqueado_por is None


def test_failed_deployment_reconciliation_uses_terminal_rules(reconciliation_resources) -> None:
    request, order, delivery, site = reconciliation_resources(deployment=True)
    now = datetime.now(timezone.utc)
    api2 = client(lambda http_request: httpx.Response(200, json=deployment_status(order, request, site, state="FALLIDA", error="fallo confirmado"), request=http_request))
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is True
    api2.close()
    with Session(get_engine()) as session:
        assert session.get(OrdenDespliegue, order.orden_id).estado == "FALLIDA"
        assert session.get(Sitio, site.sitio_id).despliegue_bloqueado_por is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("orden_id", lambda: str(uuid4())),
        ("solicitud_id", lambda: str(uuid4())),
        ("sitio_id", lambda: str(uuid4())),
        ("revision_sitio", lambda: 2),
        ("artefacto_id", lambda: "artifact-other"),
        ("despliegue_externo_id", lambda: None),
        ("estado_vercel", lambda: "BUILDING"),
        ("destino_activado", lambda: "http://public.example.test"),
        ("destino_activado", lambda: "https://other.example.test"),
    ],
)
def test_invalid_deployment_reconciliation_is_not_applied_or_unblocked(reconciliation_resources, field, value) -> None:
    request, order, delivery, site = reconciliation_resources(deployment=True)
    now = datetime.now(timezone.utc)
    payload = deployment_status(order, request, site, state="DESPLEGADA")
    payload[field] = value()
    api2 = client(lambda http_request: httpx.Response(200, json=payload, request=http_request))
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is False
    api2.close()
    with Session(get_engine()) as session:
        stored_order = session.get(OrdenDespliegue, order.orden_id)
        stored_site = session.get(Sitio, site.sitio_id)
        outbox = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_order.estado == "PENDIENTE"
        assert stored_site.despliegue_bloqueado_por == order.orden_id
        assert outbox.estado_entrega == "PENDIENTE" and outbox.intentos_envio == 0


def test_known_pending_deployment_preserves_lock(reconciliation_resources) -> None:
    request, order, delivery, site = reconciliation_resources(deployment=True)
    now = datetime.now(timezone.utc)
    api2 = client(lambda http_request: httpx.Response(200, json=deployment_status(order, request, site, state="EN_PROCESO"), request=http_request))
    assert process_claimed_reconciliation(get_session_factory(), claim=claim(delivery.entrega_id, now), dispatcher=api2, now=now) is True
    api2.close()
    with Session(get_engine()) as session:
        assert session.get(OrdenDespliegue, order.orden_id).estado == "EN_PROCESO"
        assert session.get(Sitio, site.sitio_id).despliegue_bloqueado_por == order.orden_id


def test_replaced_worker_cannot_reconcile(reconciliation_resources) -> None:
    _, _, delivery, _ = reconciliation_resources()
    now = datetime.now(timezone.utc)
    first = claim(delivery.entrega_id, now)
    second = claim(delivery.entrega_id, first.reclamada_hasta + timedelta(seconds=1))
    with Session(get_engine()) as session:
        with session.begin():
            with pytest.raises(OutboxClaimLostError):
                prepare_claimed_reconciliation(session, claim=first, now=second.reclamada_hasta - timedelta(seconds=1))
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored.reclamante_id == second.reclamante_id and stored.fence_version == second.fence_version
