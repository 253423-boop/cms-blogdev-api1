from datetime import datetime, timedelta, timezone
import json
import logging
import threading
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import get_engine, get_session_factory
from app.models import EntregaPendiente, OrdenDespliegue, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario
from app.workers import outbox as worker
from app.services.construcciones import register_construction_result
from app.services.api2_dispatch import (
    API2DispatchClient,
    API2DispatchConfigurationError,
    API2DispatchConflictError,
    API2DispatchError,
    API2ReconciliationError,
)
from app.services import outbox as outbox_service
from app.services.outbox import (
    OutboxClaimLostError,
    OutboxOperationStateError,
    claim_pending_deliveries,
    complete_callback_delivery,
    confirm_claimed_delivery,
    prepare_claimed_delivery,
    process_claimed_delivery,
    record_dispatch_error,
    release_claim,
)


SHA256 = "a" * 64
OUTBOUND_TOKEN = "b" * 43


@pytest.fixture
def outbox_resources():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def construction(*, state: str = "PENDIENTE") -> tuple[SolicitudConstruccion, EntregaPendiente]:
        user = Usuario(
            usuario_id=uuid4(),
            email=f"dispatch-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash("Dispatch-password-42"),
            activo=True,
        )
        site = Sitio(
            sitio_id=uuid4(),
            slug=f"dispatch-{uuid4()}",
            nombre="Despacho",
            editorial_habilitado=True,
            revision_actual=1,
        )
        request = SolicitudConstruccion(
            solicitud_id=uuid4(),
            sitio_id=site.sitio_id,
            revision_sitio=1,
            solicitada_por=user.usuario_id,
            clave_idempotencia=uuid4(),
            huella_peticion=SHA256,
            estado=state,
            artefacto_id="artifact-terminal" if state == "GENERADA" else None,
            checksum_artefacto=SHA256 if state == "GENERADA" else None,
        )
        delivery = EntregaPendiente(
            entrega_id=uuid4(), tipo="CONSTRUIR", referencia_id=request.solicitud_id, proximo_envio_en=datetime.now(timezone.utc)
        )
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([
                    user,
                    site,
                    RevisionSitio(sitio_id=site.sitio_id, revision_sitio=1, snapshot_publico={"sitio": {"slug": site.slug}}, checksum_snapshot=SHA256, motivo="dispatch"),
                    request,
                    delivery,
                ])
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return request, delivery

    def deployment() -> tuple[OrdenDespliegue, SolicitudConstruccion, EntregaPendiente, Sitio]:
        user = Usuario(
            usuario_id=uuid4(),
            email=f"dispatch-deployment-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash("Dispatch-password-42"),
            activo=True,
        )
        site = Sitio(
            sitio_id=uuid4(),
            slug=f"dispatch-deployment-{uuid4()}",
            nombre="Despacho despliegue",
            editorial_habilitado=True,
            revision_actual=1,
        )
        request = SolicitudConstruccion(
            solicitud_id=uuid4(),
            sitio_id=site.sitio_id,
            revision_sitio=1,
            solicitada_por=user.usuario_id,
            clave_idempotencia=uuid4(),
            huella_peticion=SHA256,
            estado="GENERADA",
            artefacto_id="artifact-stable",
            checksum_artefacto=SHA256,
        )
        order = OrdenDespliegue(
            orden_id=uuid4(),
            solicitud_id=request.solicitud_id,
            sitio_id=site.sitio_id,
            revision_sitio=1,
            autorizada_por=user.usuario_id,
            clave_idempotencia=uuid4(),
            huella_peticion=SHA256,
            estado="PENDIENTE",
        )
        delivery = EntregaPendiente(
            entrega_id=uuid4(), tipo="DESPLEGAR", referencia_id=order.orden_id, proximo_envio_en=datetime.now(timezone.utc)
        )
        site.despliegue_bloqueado_por = order.orden_id
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([
                    user,
                    site,
                    RevisionSitio(sitio_id=site.sitio_id, revision_sitio=1, snapshot_publico={"sitio": {"slug": site.slug}}, checksum_snapshot=SHA256, motivo="dispatch"),
                    request,
                ])
                session.flush()
                session.add_all([order, delivery])
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return order, request, delivery, site

    yield construction, deployment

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


def claim(delivery_id: UUID, *, now: datetime, lease_seconds: int = 60):
    worker = uuid4()
    with Session(get_engine()) as session:
        with session.begin():
            claims = claim_pending_deliveries(session, worker_id=worker, lease_seconds=lease_seconds, batch_size=10, now=now)
    return next(item for item in claims if item.entrega_id == delivery_id)


def dispatch_client(handler) -> API2DispatchClient:
    return API2DispatchClient(
        settings=Settings(
            api2_base_url="https://api2.test",
            api2_outbound_service_token=OUTBOUND_TOKEN,
            outbox_http_timeout_seconds=2,
        ),
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize("status_code", [200, 202])
def test_construction_dispatch_acceptance_uses_stable_contract_and_completes_outbox(outbox_resources, status_code: int, caplog) -> None:
    caplog.set_level(logging.INFO)
    request, delivery = outbox_resources[0]()
    now = datetime.now(timezone.utc)
    captured: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        captured.append(http_request)
        return httpx.Response(status_code, request=http_request)

    client = dispatch_client(handler)
    assert process_claimed_delivery(get_session_factory(), claim=claim(delivery.entrega_id, now=now), dispatcher=client, now=now) is True
    client.close()

    assert len(captured) == 1
    assert "event=outbox_post_started" in caplog.text
    assert "event=outbox_post_accepted" in caplog.text
    assert OUTBOUND_TOKEN not in caplog.text
    assert captured[0].method == "POST" and captured[0].url.path == "/generaciones"
    assert captured[0].headers["authorization"] == f"Bearer {OUTBOUND_TOKEN}"
    assert json.loads(captured[0].content) == {"solicitud_id": str(request.solicitud_id), "sitio_id": str(request.sitio_id), "revision_sitio": 1}
    with Session(get_engine()) as session:
        stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_request is not None and stored_request.estado == "EN_PROCESO"
        assert stored_delivery is not None and stored_delivery.estado_entrega == "ENTREGADA"
        assert stored_delivery.intentos_envio == 1 and stored_delivery.reclamante_id is None


@pytest.mark.parametrize("outcome", [409, 500, "timeout", "connection"])
def test_construction_dispatch_uncertain_outcomes_preserve_operation_and_delivery(outbox_resources, outcome: int | str, caplog) -> None:
    caplog.set_level(logging.INFO)
    request, delivery = outbox_resources[0]()
    now = datetime.now(timezone.utc)

    def handler(http_request: httpx.Request) -> httpx.Response:
        if outcome == "timeout":
            raise httpx.ReadTimeout("timeout", request=http_request)
        if outcome == "connection":
            raise httpx.ConnectError("unavailable", request=http_request)
        return httpx.Response(outcome, request=http_request)

    client = dispatch_client(handler)
    assert process_claimed_delivery(get_session_factory(), claim=claim(delivery.entrega_id, now=now), dispatcher=client, now=now) is False
    client.close()
    assert "event=outbox_post_uncertain" in caplog.text
    assert OUTBOUND_TOKEN not in caplog.text

    with Session(get_engine()) as session:
        stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_request is not None and stored_request.estado == "EN_PROCESO"
        assert stored_delivery is not None and stored_delivery.estado_entrega == "PENDIENTE"
        assert stored_delivery.intentos_envio == 1 and stored_delivery.ultimo_error is not None


@pytest.mark.parametrize("status_code", [200, 202])
def test_deployment_dispatch_preserves_editorial_lock_and_uses_generated_artifact(outbox_resources, status_code: int) -> None:
    order, request, delivery, site = outbox_resources[1]()
    now = datetime.now(timezone.utc)
    captured: list[httpx.Request] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        captured.append(http_request)
        return httpx.Response(status_code, request=http_request)

    client = dispatch_client(handler)
    assert process_claimed_delivery(get_session_factory(), claim=claim(delivery.entrega_id, now=now), dispatcher=client, now=now) is True
    client.close()

    assert captured[0].url.path == "/despliegues"
    assert json.loads(captured[0].content) == {
        "orden_id": str(order.orden_id),
        "solicitud_id": str(request.solicitud_id),
        "sitio_id": str(site.sitio_id),
        "revision_sitio": 1,
        "artefacto_id": "artifact-stable",
    }
    with Session(get_engine()) as session:
        stored_order = session.get(OrdenDespliegue, order.orden_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        stored_site = session.get(Sitio, site.sitio_id)
        assert stored_order is not None and stored_order.estado == "EN_PROCESO"
        assert stored_delivery is not None and stored_delivery.estado_entrega == "ENTREGADA"
        assert stored_site is not None and stored_site.despliegue_bloqueado_por == order.orden_id


@pytest.mark.parametrize("outcome", [409, "timeout"])
def test_deployment_dispatch_uncertain_outcomes_keep_editorial_lock(outbox_resources, outcome: int | str) -> None:
    order, _, delivery, site = outbox_resources[1]()
    now = datetime.now(timezone.utc)

    def handler(http_request: httpx.Request) -> httpx.Response:
        if outcome == "timeout":
            raise httpx.ReadTimeout("timeout", request=http_request)
        return httpx.Response(outcome, request=http_request)

    client = dispatch_client(handler)
    assert process_claimed_delivery(get_session_factory(), claim=claim(delivery.entrega_id, now=now), dispatcher=client, now=now) is False
    client.close()

    with Session(get_engine()) as session:
        stored_order = session.get(OrdenDespliegue, order.orden_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        stored_site = session.get(Sitio, site.sitio_id)
        assert stored_order is not None and stored_order.estado == "EN_PROCESO"
        assert stored_delivery is not None and stored_delivery.estado_entrega == "PENDIENTE"
        assert stored_site is not None and stored_site.despliegue_bloqueado_por == order.orden_id


def test_terminal_callback_before_http_response_is_preserved_while_delivery_is_confirmed(outbox_resources) -> None:
    request, delivery = outbox_resources[0]()
    now = datetime.now(timezone.utc)

    class CallbackDispatcher:
        def dispatch_construction(self, _payload) -> None:
            with Session(get_engine()) as session:
                with session.begin():
                    stored = session.get(SolicitudConstruccion, request.solicitud_id)
                    assert stored is not None
                    stored.estado = "GENERADA"
                    stored.artefacto_id = "artifact-callback"
                    stored.checksum_artefacto = SHA256

    assert process_claimed_delivery(get_session_factory(), claim=claim(delivery.entrega_id, now=now), dispatcher=CallbackDispatcher(), now=now) is True
    with Session(get_engine()) as session:
        stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_request is not None and stored_request.estado == "GENERADA"
        assert stored_delivery is not None and stored_delivery.estado_entrega == "ENTREGADA"


def test_long_http_renews_lease_and_prevents_a_second_post(outbox_resources, monkeypatch) -> None:
    request, delivery = outbox_resources[0]()
    now = datetime.now(timezone.utc)
    first_claim = claim(delivery.entrega_id, now=now, lease_seconds=1)
    post_started = threading.Event()
    lease_renewed = threading.Event()
    allow_response = threading.Event()
    calls: list[httpx.Request] = []
    renewal_count = 0
    original_renew_lease = outbox_service.renew_lease

    def observe_renewal(*args, **kwargs):
        nonlocal renewal_count
        renewed = original_renew_lease(*args, **kwargs)
        renewal_count += 1
        if renewal_count == 2:
            lease_renewed.set()
        return renewed

    def handler(http_request: httpx.Request) -> httpx.Response:
        calls.append(http_request)
        post_started.set()
        assert allow_response.wait(timeout=10)
        return httpx.Response(202, request=http_request)

    monkeypatch.setattr(outbox_service, "renew_lease", observe_renewal)
    api2 = dispatch_client(handler)
    result: list[bool] = []
    failure: list[BaseException] = []

    def dispatch() -> None:
        try:
            result.append(
                process_claimed_delivery(
                    get_session_factory(),
                    claim=first_claim,
                    dispatcher=api2,
                    lease_seconds=1,
                )
            )
        except BaseException as error:
            failure.append(error)

    first_worker = threading.Thread(target=dispatch)
    first_worker.start()
    assert post_started.wait(timeout=10)
    assert lease_renewed.wait(timeout=10)
    with Session(get_engine()) as session:
        with session.begin():
            second_claims = claim_pending_deliveries(
                session,
                worker_id=uuid4(),
                lease_seconds=1,
                batch_size=10,
                now=first_claim.reclamada_hasta + timedelta(milliseconds=100),
            )
    assert second_claims == []
    allow_response.set()
    first_worker.join(timeout=10)
    api2.close()

    assert not first_worker.is_alive()
    assert not failure and result == [True]
    assert len(calls) == 1
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None and stored.estado_entrega == "ENTREGADA"
        assert stored.intentos_envio == 1 and stored.fence_version == first_claim.fence_version


def test_renewal_database_failure_does_not_persist_a_late_http_response(outbox_resources, monkeypatch) -> None:
    _, delivery = outbox_resources[0]()
    first_claim = claim(delivery.entrega_id, now=datetime.now(timezone.utc), lease_seconds=1)
    renewal_failed = threading.Event()
    renewal_count = 0
    original_renew_lease = outbox_service.renew_lease

    def fail_heartbeat(*args, **kwargs):
        nonlocal renewal_count
        renewal_count += 1
        if renewal_count == 2:
            renewal_failed.set()
            raise OperationalError("UPDATE entregas_pendientes", {}, RuntimeError("database unavailable"))
        return original_renew_lease(*args, **kwargs)

    def handler(http_request: httpx.Request) -> httpx.Response:
        assert renewal_failed.wait(timeout=10)
        return httpx.Response(202, request=http_request)

    monkeypatch.setattr(outbox_service, "renew_lease", fail_heartbeat)
    api2 = dispatch_client(handler)
    with pytest.raises(OperationalError):
        process_claimed_delivery(
            get_session_factory(),
            claim=first_claim,
            dispatcher=api2,
            lease_seconds=1,
        )
    api2.close()

    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None and stored.estado_entrega == "PENDIENTE"
        assert stored.intentos_envio == 1 and stored.ultimo_error is None


def test_worker_retries_missing_generation_idempotently_without_exposing_secrets(outbox_resources, caplog) -> None:
    caplog.set_level(logging.INFO)
    request, delivery = outbox_resources[0]()
    with Session(get_engine()) as session:
        with session.begin():
            stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
            stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
            assert stored_request is not None and stored_delivery is not None
            stored_request.estado = "EN_PROCESO"
            stored_delivery.intentos_envio = 1

    class MissingDispatcher:
        reconciliation_calls = 0
        post_calls = 0

        def get_generation_status(self, _solicitud_id):
            self.reconciliation_calls += 1
            return None

        def dispatch_construction(self, _payload):
            self.post_calls += 1

    dispatcher = MissingDispatcher()
    configured = Settings(
        api2_base_url="https://api2.test",
        api2_outbound_service_token=OUTBOUND_TOKEN,
        outbox_max_attempts=8,
    )
    assert worker.process_batch(
        session_factory=get_session_factory(),
        dispatcher=dispatcher,
        settings=configured,
        worker_id=uuid4(),
    ) == 1
    assert dispatcher.reconciliation_calls == 1
    assert dispatcher.post_calls == 1
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None
        assert stored.estado_entrega == "ENTREGADA"
        assert stored.ultimo_error is None
        assert stored.reclamante_id is None and stored.reclamada_hasta is None
        assert stored.intentos_envio == 2
    assert "event=outbox_claim" in caplog.text
    assert "event=outbox_reconcile_started" in caplog.text
    assert "event=outbox_reconcile_missing_retry" in caplog.text
    assert "event=outbox_post_accepted" in caplog.text
    assert OUTBOUND_TOKEN not in caplog.text
    assert "Authorization" not in caplog.text


def test_worker_suspends_missing_generation_when_attempts_are_exhausted(outbox_resources) -> None:
    request, delivery = outbox_resources[0]()
    with Session(get_engine()) as session:
        with session.begin():
            stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
            stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
            assert stored_request is not None and stored_delivery is not None
            stored_request.estado = "EN_PROCESO"
            stored_delivery.intentos_envio = 2

    class MissingDispatcher:
        post_calls = 0

        def get_generation_status(self, _solicitud_id):
            return None

        def dispatch_construction(self, _payload):
            self.post_calls += 1

    dispatcher = MissingDispatcher()
    assert worker.process_batch(
        session_factory=get_session_factory(),
        dispatcher=dispatcher,
        settings=Settings(api2_base_url="https://api2.test", api2_outbound_service_token=OUTBOUND_TOKEN, outbox_max_attempts=2),
        worker_id=uuid4(),
    ) == 1
    assert dispatcher.post_calls == 0
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None
        assert stored.estado_entrega == "PENDIENTE"
        assert stored.intentos_envio == 2
        assert stored.ultimo_error == "INTERVENCION_MANUAL_INTENTOS_AGOTADOS"


def test_worker_reschedules_missing_generation_when_the_repost_is_uncertain(outbox_resources) -> None:
    request, delivery = outbox_resources[0]()
    before_retry = datetime.now(timezone.utc)
    with Session(get_engine()) as session:
        with session.begin():
            stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
            stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
            assert stored_request is not None and stored_delivery is not None
            stored_request.estado = "EN_PROCESO"
            stored_delivery.intentos_envio = 1
            stored_delivery.proximo_envio_en = before_retry - timedelta(seconds=1)

    class MissingThenUnavailableDispatcher:
        def get_generation_status(self, _solicitud_id):
            return None

        def dispatch_construction(self, _payload):
            raise API2DispatchError("unavailable")

    assert worker.process_batch(
        session_factory=get_session_factory(),
        dispatcher=MissingThenUnavailableDispatcher(),
        settings=Settings(
            api2_base_url="https://api2.test",
            api2_outbound_service_token=OUTBOUND_TOKEN,
            outbox_retry_base_seconds=30,
            outbox_retry_max_seconds=30,
        ),
        worker_id=uuid4(),
    ) == 1
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None
        assert stored.estado_entrega == "PENDIENTE"
        assert stored.intentos_envio == 2
        assert stored.ultimo_error == "ENVIO_INCIERTO"
        assert stored.proximo_envio_en >= before_retry + timedelta(seconds=29)


def test_worker_keeps_missing_deployment_under_manual_intervention(outbox_resources) -> None:
    order, _, delivery, _ = outbox_resources[1]()
    with Session(get_engine()) as session:
        with session.begin():
            stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
            assert stored_delivery is not None
            stored_delivery.intentos_envio = 1
            stored_delivery.proximo_envio_en = datetime.now(timezone.utc) - timedelta(seconds=1)

    class MissingDeploymentDispatcher:
        post_calls = 0

        def get_deployment_status(self, _orden_id):
            return None

        def dispatch_deployment(self, _payload):
            self.post_calls += 1

    dispatcher = MissingDeploymentDispatcher()
    assert worker.process_batch(
        session_factory=get_session_factory(),
        dispatcher=dispatcher,
        settings=Settings(api2_base_url="https://api2.test", api2_outbound_service_token=OUTBOUND_TOKEN),
        worker_id=uuid4(),
    ) == 1
    assert dispatcher.post_calls == 0
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None
        assert stored.estado_entrega == "PENDIENTE"
        assert stored.ultimo_error == "INTERVENCION_MANUAL_API2_NO_ENCONTRADA"
        assert order.orden_id == delivery.referencia_id


def test_worker_suspends_idempotency_conflicts_without_changing_business_state(outbox_resources) -> None:
    request, delivery = outbox_resources[0]()

    class ConflictDispatcher:
        def dispatch_construction(self, _payload) -> None:
            raise API2DispatchConflictError("conflict")

    assert worker.process_batch(
        session_factory=get_session_factory(),
        dispatcher=ConflictDispatcher(),
        settings=Settings(api2_base_url="https://api2.test", api2_outbound_service_token=OUTBOUND_TOKEN),
        worker_id=uuid4(),
    ) == 1
    with Session(get_engine()) as session:
        stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_request is not None and stored_delivery is not None
        assert stored_request.estado == "EN_PROCESO"
        assert stored_delivery.intentos_envio == 1
        assert stored_delivery.ultimo_error == "INTERVENCION_MANUAL_CONFLICTO_IDEMPOTENCIA_API2"


def test_worker_suspends_exhausted_attempts_after_uncertain_reconciliation(outbox_resources) -> None:
    request, delivery = outbox_resources[0]()
    with Session(get_engine()) as session:
        with session.begin():
            stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
            stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
            assert stored_request is not None and stored_delivery is not None
            stored_request.estado = "EN_PROCESO"
            stored_delivery.intentos_envio = 2

    class UncertainDispatcher:
        def get_generation_status(self, _solicitud_id):
            raise API2ReconciliationError("unavailable")

    assert worker.process_batch(
        session_factory=get_session_factory(),
        dispatcher=UncertainDispatcher(),
        settings=Settings(api2_base_url="https://api2.test", api2_outbound_service_token=OUTBOUND_TOKEN, outbox_max_attempts=2),
        worker_id=uuid4(),
    ) == 1
    with Session(get_engine()) as session:
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_delivery is not None
        assert stored_delivery.intentos_envio == 2
        assert stored_delivery.ultimo_error == "INTERVENCION_MANUAL_INTENTOS_AGOTADOS"


def test_terminal_operation_is_not_reverted_or_dispatched(outbox_resources) -> None:
    request, delivery = outbox_resources[0](state="GENERADA")
    now = datetime.now(timezone.utc)
    called = False

    def handler(http_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(202, request=http_request)

    client = dispatch_client(handler)
    with pytest.raises(OutboxOperationStateError, match="no esta disponible"):
        process_claimed_delivery(get_session_factory(), claim=claim(delivery.entrega_id, now=now), dispatcher=client, now=now)
    client.close()

    assert called is False
    with Session(get_engine()) as session:
        stored_request = session.get(SolicitudConstruccion, request.solicitud_id)
        stored_delivery = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored_request is not None and stored_request.estado == "GENERADA"
        assert stored_delivery is not None and stored_delivery.estado_entrega == "PENDIENTE"
        assert stored_delivery.intentos_envio == 0


def test_expired_or_replaced_claim_cannot_prepare_confirm_or_record_error(outbox_resources) -> None:
    _, delivery = outbox_resources[0]()
    now = datetime.now(timezone.utc)
    first_claim = claim(delivery.entrega_id, now=now)
    with Session(get_engine()) as session:
        with session.begin():
            with pytest.raises(OutboxClaimLostError):
                prepare_claimed_delivery(session, claim=first_claim, now=first_claim.reclamada_hasta)

    second_claim = claim(delivery.entrega_id, now=first_claim.reclamada_hasta + timedelta(seconds=1))
    with Session(get_engine()) as session:
        with session.begin():
            with pytest.raises(OutboxClaimLostError):
                confirm_claimed_delivery(session, claim=first_claim, now=second_claim.reclamada_hasta - timedelta(seconds=1))
            with pytest.raises(OutboxClaimLostError):
                record_dispatch_error(session, claim=first_claim, error_code="ENVIO_INCIERTO", now=second_claim.reclamada_hasta - timedelta(seconds=1))
            assert release_claim(session, entrega_id=delivery.entrega_id, worker_id=first_claim.reclamante_id, fence_version=first_claim.fence_version, now=second_claim.reclamada_hasta - timedelta(seconds=1)) is False

    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery.entrega_id)
        assert stored is not None and stored.reclamante_id == second_claim.reclamante_id
        assert stored.fence_version == second_claim.fence_version and stored.estado_entrega == "PENDIENTE"


def test_worker_continues_after_terminal_callback_invalidates_one_claim(outbox_resources, monkeypatch, caplog) -> None:
    """A terminal callback may win a claim without stopping the rest of the batch."""
    caplog.set_level(logging.INFO)
    callback_request, callback_delivery = outbox_resources[0]()
    next_request, next_delivery = outbox_resources[0]()
    with Session(get_engine()) as session:
        with session.begin():
            stored_request = session.get(SolicitudConstruccion, callback_request.solicitud_id)
            stored_delivery = session.get(EntregaPendiente, callback_delivery.entrega_id)
            next_stored_delivery = session.get(EntregaPendiente, next_delivery.entrega_id)
            assert stored_request is not None and stored_delivery is not None and next_stored_delivery is not None
            stored_request.estado = "EN_PROCESO"
            stored_delivery.intentos_envio = 1
            # Keep the batch assertion independent from a clock tick between fixture creation and claim.
            stored_delivery.proximo_envio_en = datetime.now(timezone.utc) - timedelta(seconds=1)
            next_stored_delivery.proximo_envio_en = datetime.now(timezone.utc) - timedelta(seconds=1)

    original_reconcile = worker.process_claimed_reconciliation
    original_process = worker.process_claimed_delivery
    processed_claims: list[UUID] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        assert http_request.url.path == "/generaciones"
        return httpx.Response(202, request=http_request)

    api2 = dispatch_client(handler)

    def callback_then_reconcile(session_factory, *, claim, dispatcher, lease_seconds):
        processed_claims.append(claim.entrega_id)
        with Session(get_engine()) as session:
            with session.begin():
                register_construction_result(
                    session,
                    solicitud_id=callback_request.solicitud_id,
                    estado="GENERADA",
                    artefacto_id="artifact-callback",
                    checksum_artefacto=SHA256,
                    ultimo_error=None,
                    sitio_id=callback_request.sitio_id,
                    revision_sitio=callback_request.revision_sitio,
                )
                complete_callback_delivery(session, tipo="CONSTRUIR", referencia_id=callback_request.solicitud_id)
        return original_reconcile(
            session_factory,
            claim=claim,
            dispatcher=dispatcher,
            lease_seconds=lease_seconds,
        )

    def observe_delivery(session_factory, *, claim, dispatcher, lease_seconds):
        processed_claims.append(claim.entrega_id)
        return original_process(session_factory, claim=claim, dispatcher=dispatcher, lease_seconds=lease_seconds)

    monkeypatch.setattr(worker, "process_claimed_reconciliation", callback_then_reconcile)
    monkeypatch.setattr(worker, "process_claimed_delivery", observe_delivery)
    configured = Settings(api2_base_url="https://api2.test", api2_outbound_service_token=OUTBOUND_TOKEN, outbox_batch_size=2)
    try:
        assert worker.process_batch(
            session_factory=get_session_factory(),
            dispatcher=api2,
            settings=configured,
            worker_id=uuid4(),
        ) == 2
    finally:
        api2.close()

    assert set(processed_claims) == {callback_delivery.entrega_id, next_delivery.entrega_id}
    assert "event=outbox_lease_lost" in caplog.text
    with Session(get_engine()) as session:
        callback_stored = session.get(EntregaPendiente, callback_delivery.entrega_id)
        callback_operation = session.get(SolicitudConstruccion, callback_request.solicitud_id)
        next_stored = session.get(EntregaPendiente, next_delivery.entrega_id)
        next_operation = session.get(SolicitudConstruccion, next_request.solicitud_id)
        assert callback_stored is not None and callback_stored.estado_entrega == "ENTREGADA"
        assert callback_operation is not None and callback_operation.estado == "GENERADA"
        assert next_stored is not None and next_stored.estado_entrega == "ENTREGADA"
        assert next_operation is not None and next_operation.estado == "EN_PROCESO"


def test_configuration_is_required_before_dispatch_client_creation() -> None:
    with pytest.raises(API2DispatchConfigurationError):
        API2DispatchClient(settings=Settings(api2_base_url=None, api2_outbound_service_token=None))


def test_generation_reconciliation_does_not_parse_api2_not_found_error_body() -> None:
    solicitud_id = uuid4()

    def handler(http_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"not-json", request=http_request)

    client = dispatch_client(handler)
    try:
        assert client.get_generation_status(solicitud_id) is None
    finally:
        client.close()
