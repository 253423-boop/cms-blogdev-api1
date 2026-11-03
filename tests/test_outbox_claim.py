from datetime import datetime, timedelta, timezone
import queue
import threading
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_engine
from app.models import EntregaPendiente
from app.services.outbox import (
    claimed_delivery_requires_reconciliation,
    claim_pending_deliveries,
    release_claim,
    renew_lease,
    resume_manual_delivery,
)


@pytest.fixture
def deliveries():
    delivery_ids: list[UUID] = []

    def create(
        *,
        due_at: datetime | None = None,
        state: str = "PENDIENTE",
        claimant_id: UUID | None = None,
        claimed_until: datetime | None = None,
        attempts: int = 0,
        error_code: str | None = None,
    ) -> UUID:
        delivery = EntregaPendiente(
            entrega_id=uuid4(),
            tipo="CONSTRUIR",
            referencia_id=uuid4(),
            estado_entrega=state,
            proximo_envio_en=due_at or datetime.now(timezone.utc),
            reclamante_id=claimant_id,
            reclamada_hasta=claimed_until,
            intentos_envio=attempts,
            ultimo_error=error_code,
        )
        delivery_id = delivery.entrega_id
        with Session(get_engine()) as session:
            with session.begin():
                session.add(delivery)
        delivery_ids.append(delivery_id)
        return delivery_id

    yield create
    with get_engine().begin() as connection:
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.entrega_id.in_(delivery_ids)))


def claim(*, worker_id: UUID, now: datetime, batch_size: int = 25):
    with Session(get_engine()) as session:
        with session.begin():
            return claim_pending_deliveries(
                session,
                worker_id=worker_id,
                lease_seconds=60,
                batch_size=batch_size,
                now=now,
            )


def test_fence_schema_and_eligibility_index(deliveries) -> None:
    delivery_id = deliveries()
    inspector = inspect(get_engine())
    columns = {column["name"]: column for column in inspector.get_columns("entregas_pendientes")}
    constraints = {constraint["name"] for constraint in inspector.get_check_constraints("entregas_pendientes")}
    indexes = {index["name"] for index in inspector.get_indexes("entregas_pendientes")}
    assert columns["fence_version"]["nullable"] is False
    assert "ck_entregas_pendientes_fence_no_negativo" in constraints
    assert "ix_entregas_pendientes_elegibles" in indexes
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery_id)
        assert stored is not None and stored.fence_version == 0
    with pytest.raises(IntegrityError):
        with Session(get_engine()) as session:
            with session.begin():
                session.add(EntregaPendiente(entrega_id=uuid4(), tipo="CONSTRUIR", referencia_id=uuid4(), fence_version=-1))


def test_claim_selects_due_pending_deliveries_in_order_and_respects_batch(deliveries) -> None:
    now = datetime.now(timezone.utc)
    first = deliveries(due_at=now - timedelta(seconds=3))
    second = deliveries(due_at=now - timedelta(seconds=2))
    future = deliveries(due_at=now + timedelta(seconds=1))
    delivered = deliveries(due_at=now - timedelta(seconds=4), state="ENTREGADA")
    claims = claim(worker_id=uuid4(), now=now, batch_size=2)
    assert [item.entrega_id for item in claims] == [first, second]
    assert all(item.fence_version == 1 for item in claims)
    with Session(get_engine()) as session:
        claimed = session.get(EntregaPendiente, first)
        future_delivery = session.get(EntregaPendiente, future)
        delivered_delivery = session.get(EntregaPendiente, delivered)
        assert claimed is not None and claimed.intentos_envio == 0 and claimed.estado_entrega == "PENDIENTE"
        assert future_delivery is not None and future_delivery.reclamante_id is None
        assert delivered_delivery is not None and delivered_delivery.reclamante_id is None


def test_claim_skips_current_lease_and_recovers_expired_lease(deliveries) -> None:
    now = datetime.now(timezone.utc)
    previous_worker = uuid4()
    active = deliveries(due_at=now - timedelta(seconds=1), claimant_id=previous_worker, claimed_until=now + timedelta(seconds=1))
    expired = deliveries(due_at=now - timedelta(seconds=1), claimant_id=previous_worker, claimed_until=now - timedelta(seconds=1))
    worker = uuid4()
    claims = claim(worker_id=worker, now=now)
    assert [item.entrega_id for item in claims] == [expired]
    with Session(get_engine()) as session:
        active_delivery = session.get(EntregaPendiente, active)
        expired_delivery = session.get(EntregaPendiente, expired)
        assert active_delivery is not None and active_delivery.reclamante_id == previous_worker and active_delivery.fence_version == 0
        assert expired_delivery is not None and expired_delivery.reclamante_id == worker and expired_delivery.fence_version == 1


def test_renew_and_release_require_current_worker_and_fence(deliveries) -> None:
    now = datetime.now(timezone.utc)
    delivery_id = deliveries(due_at=now - timedelta(seconds=1))
    worker = uuid4()
    claim_data = claim(worker_id=worker, now=now)[0]
    with Session(get_engine()) as session:
        with session.begin():
            renewed = renew_lease(session, entrega_id=delivery_id, worker_id=worker, fence_version=claim_data.fence_version, lease_seconds=60, now=now + timedelta(seconds=1))
            assert renewed is not None
            assert renew_lease(session, entrega_id=delivery_id, worker_id=uuid4(), fence_version=claim_data.fence_version, lease_seconds=60, now=now + timedelta(seconds=2)) is None
            assert release_claim(session, entrega_id=delivery_id, worker_id=worker, fence_version=claim_data.fence_version, now=now + timedelta(seconds=2)) is True
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery_id)
        assert stored is not None
        assert stored.reclamante_id is None and stored.reclamada_hasta is None
        assert stored.fence_version == claim_data.fence_version
        assert stored.estado_entrega == "PENDIENTE" and stored.intentos_envio == 0


def test_expired_claim_is_fenced_from_old_worker(deliveries) -> None:
    now = datetime.now(timezone.utc)
    delivery_id = deliveries(due_at=now - timedelta(seconds=1))
    first_worker = uuid4()
    first = claim(worker_id=first_worker, now=now)[0]
    second_worker = uuid4()
    second = claim(worker_id=second_worker, now=first.reclamada_hasta + timedelta(seconds=1))[0]
    assert second.fence_version == first.fence_version + 1
    with Session(get_engine()) as session:
        with session.begin():
            assert renew_lease(session, entrega_id=delivery_id, worker_id=first_worker, fence_version=first.fence_version, lease_seconds=60, now=first.reclamada_hasta + timedelta(seconds=1)) is None
            assert release_claim(session, entrega_id=delivery_id, worker_id=first_worker, fence_version=first.fence_version, now=first.reclamada_hasta + timedelta(seconds=1)) is False
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, delivery_id)
        assert stored is not None and stored.reclamante_id == second_worker and stored.fence_version == second.fence_version


def test_concurrent_workers_claim_a_delivery_once(deliveries) -> None:
    now = datetime.now(timezone.utc)
    delivery_id = deliveries(due_at=now - timedelta(seconds=1))
    start = threading.Event()
    claims: queue.Queue[list[UUID]] = queue.Queue()
    failures: queue.Queue[BaseException] = queue.Queue()

    def claim_in_thread() -> None:
        try:
            assert start.wait(timeout=10)
            result = claim(worker_id=uuid4(), now=now)
            claims.put([item.entrega_id for item in result])
        except BaseException as error:
            failures.put(error)

    first = threading.Thread(target=claim_in_thread, daemon=True)
    second = threading.Thread(target=claim_in_thread, daemon=True)
    first.start(); second.start(); start.set()
    first.join(timeout=10); second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    if not failures.empty():
        raise failures.get()
    assert sorted(len(result) for result in claims.queue) == [0, 1]
    assert sum(result.count(delivery_id) for result in claims.queue) == 1


def test_expired_or_lost_claim_cannot_be_renewed_or_released(deliveries) -> None:
    now = datetime.now(timezone.utc)
    delivery_id = deliveries(due_at=now - timedelta(seconds=1))
    worker = uuid4()
    claim_data = claim(worker_id=worker, now=now)[0]
    after_expiry = claim_data.reclamada_hasta + timedelta(seconds=1)
    with Session(get_engine()) as session:
        with session.begin():
            assert renew_lease(session, entrega_id=delivery_id, worker_id=worker, fence_version=claim_data.fence_version, lease_seconds=60, now=after_expiry) is None
            assert release_claim(session, entrega_id=delivery_id, worker_id=worker, fence_version=claim_data.fence_version, now=after_expiry) is False


def test_manual_intervention_deliveries_are_not_claimed_until_explicitly_resumed(deliveries) -> None:
    now = datetime.now(timezone.utc)
    suspended = deliveries(
        due_at=now - timedelta(seconds=1),
        attempts=1,
        error_code="INTERVENCION_MANUAL_API2_NO_ENCONTRADA",
    )
    normal = deliveries(due_at=now - timedelta(seconds=1))

    first_claims = claim(worker_id=uuid4(), now=now)
    assert [item.entrega_id for item in first_claims] == [normal]
    restarted_claims = claim(worker_id=uuid4(), now=now + timedelta(days=1))
    assert suspended not in [item.entrega_id for item in restarted_claims]

    with Session(get_engine()) as session:
        with session.begin():
            assert resume_manual_delivery(session, entrega_id=suspended, now=now + timedelta(days=1)) is True
    resumed_claims = claim(worker_id=uuid4(), now=now + timedelta(days=1))
    resumed = next(item for item in resumed_claims if item.entrega_id == suspended)
    with Session(get_engine()) as session:
        with session.begin():
            assert claimed_delivery_requires_reconciliation(session, claim=resumed, now=now + timedelta(days=1)) is True
    with Session(get_engine()) as session:
        stored = session.get(EntregaPendiente, suspended)
        assert stored is not None
        assert stored.intentos_envio == 1
        assert stored.ultimo_error == "REANUDADA_DESDE_API2_NO_ENCONTRADA"
