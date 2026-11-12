import argparse
import logging
import signal
from datetime import datetime, timezone
from threading import Event
from uuid import UUID, uuid4

from sqlalchemy.exc import DisconnectionError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.database import DatabaseConfigurationError, DatabaseConnectionError, check_database_connection, get_session_factory
from app.models import EntregaPendiente
from app.integrations.api2_dispatch import API2DispatchClient, API2DispatchConfigurationError
from app.services.outbox import (
    OutboxClaim,
    OutboxClaimLostError,
    OutboxRemoteGenerationMissingError,
    claim_pending_deliveries,
    claimed_delivery_requires_reconciliation,
    process_claimed_delivery,
    process_claimed_reconciliation,
    schedule_claimed_retry,
    suspend_claimed_delivery,
)


logger = logging.getLogger(__name__)
_MANUAL_ERRORS = frozenset({"API2_NO_ENCONTRADA", "CONFLICTO_IDEMPOTENCIA_API2", "CONFIGURACION_API2", "RECONCILIACION_CONTRADICTORIA"})


def _retry_delay(*, attempts: int, settings: Settings) -> int:
    exponent = max(0, attempts - 1)
    return min(settings.outbox_retry_base_seconds * (2 ** min(exponent, 30)), settings.outbox_retry_max_seconds)


def _delivery_snapshot(session_factory: sessionmaker[Session], claim: OutboxClaim) -> tuple[int, str | None] | None:
    with session_factory() as session:
        delivery = session.get(EntregaPendiente, claim.entrega_id)
        return None if delivery is None else (delivery.intentos_envio, delivery.ultimo_error)


def _schedule(session_factory: sessionmaker[Session], *, claim: OutboxClaim, error_code: str, delay_seconds: int) -> bool:
    with session_factory() as session:
        with session.begin():
            try:
                schedule_claimed_retry(session, claim=claim, error_code=error_code, delay_seconds=delay_seconds)
            except OutboxClaimLostError:
                logger.warning(
                    "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=schedule",
                    claim.entrega_id,
                    claim.tipo,
                    claim.reclamante_id,
                    claim.fence_version,
                )
                return False
    return True


def _suspend(session_factory: sessionmaker[Session], *, claim: OutboxClaim, reason: str) -> bool:
    with session_factory() as session:
        with session.begin():
            try:
                suspend_claimed_delivery(session, claim=claim, reason=reason)
            except OutboxClaimLostError:
                logger.warning(
                    "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=suspend",
                    claim.entrega_id,
                    claim.tipo,
                    claim.reclamante_id,
                    claim.fence_version,
                )
                return False
    return True


def process_batch(*, session_factory: sessionmaker[Session], dispatcher: object, settings: Settings, worker_id: UUID) -> int:
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        with session.begin():
            claims = claim_pending_deliveries(session, worker_id=worker_id, lease_seconds=settings.outbox_lease_seconds, batch_size=settings.outbox_batch_size, now=now)
    logger.info("event=outbox_batch_claimed worker_id=%s count=%s", worker_id, len(claims))
    for claim in claims:
        try:
            with session_factory() as session:
                with session.begin():
                    reconcile_first = claimed_delivery_requires_reconciliation(session, claim=claim)
        except OutboxClaimLostError:
            continue
        snapshot = _delivery_snapshot(session_factory, claim)
        if snapshot is None:
            continue
        attempts, _ = snapshot
        logger.info(
            "event=outbox_claim entrega_id=%s tipo=%s referencia_id=%s worker_id=%s fence_version=%s intentos_envio=%s",
            claim.entrega_id,
            claim.tipo,
            claim.referencia_id,
            claim.reclamante_id,
            claim.fence_version,
            attempts,
        )
        if not reconcile_first and attempts >= settings.outbox_max_attempts:
            _suspend(session_factory, claim=claim, reason="INTENTOS_AGOTADOS")
            continue
        try:
            succeeded = (
                process_claimed_reconciliation(
                    session_factory,
                    claim=claim,
                    dispatcher=dispatcher,
                    lease_seconds=settings.outbox_lease_seconds,
                )
                if reconcile_first
                else process_claimed_delivery(
                    session_factory,
                    claim=claim,
                    dispatcher=dispatcher,
                    lease_seconds=settings.outbox_lease_seconds,
                )
            )
        except OutboxRemoteGenerationMissingError:
            snapshot = _delivery_snapshot(session_factory, claim)
            if snapshot is None:
                continue
            attempts, _ = snapshot
            if attempts >= settings.outbox_max_attempts:
                _suspend(session_factory, claim=claim, reason="INTENTOS_AGOTADOS")
                continue
            logger.info(
                "event=outbox_reconcile_missing_retry entrega_id=%s tipo=%s referencia_id=%s worker_id=%s fence_version=%s",
                claim.entrega_id,
                claim.tipo,
                claim.referencia_id,
                claim.reclamante_id,
                claim.fence_version,
            )
            try:
                succeeded = process_claimed_delivery(
                    session_factory,
                    claim=claim,
                    dispatcher=dispatcher,
                    lease_seconds=settings.outbox_lease_seconds,
                )
            except OutboxClaimLostError:
                logger.warning(
                    "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=retry_missing",
                    claim.entrega_id,
                    claim.tipo,
                    claim.reclamante_id,
                    claim.fence_version,
                )
                continue
        except OutboxClaimLostError:
            logger.warning(
                "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=process",
                claim.entrega_id,
                claim.tipo,
                claim.reclamante_id,
                claim.fence_version,
            )
            continue
        if succeeded:
            logger.info(
                "event=outbox_completed entrega_id=%s tipo=%s referencia_id=%s worker_id=%s fence_version=%s",
                claim.entrega_id,
                claim.tipo,
                claim.referencia_id,
                claim.reclamante_id,
                claim.fence_version,
            )
            continue
        snapshot = _delivery_snapshot(session_factory, claim)
        if snapshot is None:
            continue
        attempts, error_code = snapshot
        error_code = error_code or "ENVIO_INCIERTO"
        manual = error_code in _MANUAL_ERRORS or attempts >= settings.outbox_max_attempts
        if manual:
            _suspend(
                session_factory,
                claim=claim,
                reason="INTENTOS_AGOTADOS" if attempts >= settings.outbox_max_attempts else error_code,
            )
            continue
        delay = _retry_delay(attempts=attempts, settings=settings)
        if _schedule(session_factory, claim=claim, error_code=error_code, delay_seconds=delay):
            logger.warning(
                "event=outbox_retry_scheduled entrega_id=%s tipo=%s worker_id=%s fence_version=%s error=%s delay_seconds=%s",
                claim.entrega_id,
                claim.tipo,
                claim.reclamante_id,
                claim.fence_version,
                error_code,
                delay,
            )
    return len(claims)


def run_worker(*, once: bool = False, stop_event: Event | None = None, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    worker_id = uuid4()
    stop_event = stop_event or Event()
    logger.info("event=outbox_worker_started worker_id=%s", worker_id)
    database_ready = False
    dispatcher: API2DispatchClient | None = None
    try:
        while not stop_event.is_set():
            try:
                if not database_ready:
                    check_database_connection()
                    database_ready = True
                if dispatcher is None:
                    dispatcher = API2DispatchClient(settings=settings)
                process_batch(session_factory=get_session_factory(), dispatcher=dispatcher, settings=settings, worker_id=worker_id)
            except (DatabaseConfigurationError, DatabaseConnectionError, DisconnectionError, OperationalError, API2DispatchConfigurationError) as error:
                database_ready = False
                logger.warning(
                    "event=outbox_database_unavailable worker_id=%s error_type=%s",
                    worker_id,
                    type(error).__name__,
                )
                if once:
                    if isinstance(error, API2DispatchConfigurationError):
                        raise
                    raise DatabaseConnectionError("El worker no pudo acceder a PostgreSQL.") from None
                stop_event.wait(settings.outbox_poll_interval_seconds)
                continue
            if once:
                return
            stop_event.wait(settings.outbox_poll_interval_seconds)
    finally:
        if dispatcher is not None:
            dispatcher.close()
        logger.info("event=outbox_worker_stopped worker_id=%s", worker_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="CMS BlogDev Outbox worker")
    parser.add_argument("--once", action="store_true", help="Procesa un unico lote elegible y termina.")
    args = parser.parse_args()
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    stopped = Event()
    for signal_name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, signal_name):
            signal.signal(getattr(signal, signal_name), lambda *_: stopped.set())
    run_worker(once=args.once, stop_event=stopped)


if __name__ == "__main__":
    main()
