from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from collections.abc import Callable
import logging
from threading import Event, Thread
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.models import EntregaPendiente
from app.repository import outbox as outbox_repository
from app.services.construcciones import register_construction_result, validate_construction_result_correlation
from app.services.despliegues import (
    check_and_deploy_latest_pending_construction,
    register_deployment_result,
    schedule_automatic_deployment,
    validate_deployment_result_correlation,
)


logger = logging.getLogger(__name__)
_MANUAL_INTERVENTION_PREFIX = "INTERVENCION_MANUAL_"


@dataclass(frozen=True)
class OutboxClaim:
    entrega_id: UUID
    reclamante_id: UUID
    fence_version: int
    reclamada_hasta: datetime
    tipo: str
    referencia_id: UUID


@dataclass(frozen=True)
class DispatchOperation:
    tipo: str
    payload: dict[str, str | int]


@dataclass(frozen=True)
class ReconciliationOperation:
    tipo: str
    referencia_id: UUID


class OutboxClaimLostError(RuntimeError):
    """Raised when a worker can no longer mutate its claimed delivery."""


class OutboxOperationStateError(RuntimeError):
    """Raised when a delivery's business operation cannot be dispatched."""


class OutboxRemoteGenerationMissingError(RuntimeError):
    """Raised when reconciliation proves a construction was not accepted by API 2."""


def is_manual_intervention_error(error_code: str | None) -> bool:
    return error_code is not None and error_code.startswith(_MANUAL_INTERVENTION_PREFIX)


def _utc_now(value: datetime | None) -> datetime:
    now = datetime.now(timezone.utc) if value is None else value
    if now.tzinfo is None:
        raise ValueError("Las fechas del Outbox deben incluir zona horaria UTC.")
    return now.astimezone(timezone.utc)


def claim_pending_deliveries(
    session: Session,
    *,
    worker_id: UUID,
    lease_seconds: int,
    batch_size: int,
    now: datetime | None = None,
) -> list[OutboxClaim]:
    """Claim due or expired pending deliveries inside the caller transaction."""
    if lease_seconds <= 0 or batch_size <= 0:
        raise ValueError("La duracion del lease y el tamano de lote deben ser positivos.")
    claimed_at = _utc_now(now)
    expires_at = claimed_at + timedelta(seconds=lease_seconds)
    deliveries = outbox_repository.lock_eligible_deliveries(
        session, claimed_at=claimed_at, batch_size=batch_size
    )
    claims: list[OutboxClaim] = []
    for delivery in deliveries:
        delivery.fence_version += 1
        delivery.reclamante_id = worker_id
        delivery.reclamada_hasta = expires_at
        claims.append(
            OutboxClaim(
                entrega_id=delivery.entrega_id,
                reclamante_id=worker_id,
                fence_version=delivery.fence_version,
                reclamada_hasta=expires_at,
                tipo=delivery.tipo,
                referencia_id=delivery.referencia_id,
            )
        )
    outbox_repository.flush(session)
    return claims


def renew_lease(
    session: Session,
    *,
    entrega_id: UUID,
    worker_id: UUID,
    fence_version: int,
    lease_seconds: int,
    now: datetime | None = None,
) -> datetime | None:
    """Extend a current claim, returning None when its fence has been lost."""
    if lease_seconds <= 0:
        raise ValueError("La duracion del lease debe ser positiva.")
    renewed_at = _utc_now(now)
    expires_at = renewed_at + timedelta(seconds=lease_seconds)
    renewed = outbox_repository.renew_claim(
        session,
        entrega_id=entrega_id,
        worker_id=worker_id,
        fence_version=fence_version,
        renewed_at=renewed_at,
        expires_at=expires_at,
    )
    return expires_at if renewed else None


def release_claim(
    session: Session,
    *,
    entrega_id: UUID,
    worker_id: UUID,
    fence_version: int,
    now: datetime | None = None,
) -> bool:
    """Release only a still-valid claim; it never changes delivery completion."""
    released_at = _utc_now(now)
    return outbox_repository.release_claim(
        session,
        entrega_id=entrega_id,
        worker_id=worker_id,
        fence_version=fence_version,
        released_at=released_at,
    )


def _get_current_claim(
    session: Session,
    *,
    claim: OutboxClaim,
    now: datetime,
) -> EntregaPendiente:
    delivery = outbox_repository.lock_delivery(session, claim.entrega_id)
    if (
        delivery is None
        or delivery.estado_entrega != "PENDIENTE"
        or delivery.reclamante_id != claim.reclamante_id
        or delivery.fence_version != claim.fence_version
        or delivery.reclamada_hasta is None
        or delivery.reclamada_hasta <= now
    ):
        raise OutboxClaimLostError("La reclamacion de Outbox ya no es vigente.")
    return delivery


def _prepare_construction(
    session: Session, *, delivery: EntregaPendiente
) -> DispatchOperation:
    request = outbox_repository.lock_construction(session, delivery.referencia_id)
    if request is None:
        raise OutboxOperationStateError("La solicitud de construccion no existe.")
    if request.estado == "PENDIENTE":
        request.estado = "EN_PROCESO"
    elif request.estado != "EN_PROCESO":
        raise OutboxOperationStateError("La solicitud de construccion no esta disponible para despacho.")
    return DispatchOperation(
        tipo="CONSTRUIR",
        payload={
            "solicitud_id": str(request.solicitud_id),
            "sitio_id": str(request.sitio_id),
            "revision_sitio": request.revision_sitio,
        },
    )


def _prepare_deployment(session: Session, *, delivery: EntregaPendiente) -> DispatchOperation:
    order = outbox_repository.lock_deployment(session, delivery.referencia_id)
    if order is None:
        raise OutboxOperationStateError("La orden de despliegue no existe.")
    construction = outbox_repository.lock_construction(session, order.solicitud_id)
    site = outbox_repository.lock_site(session, order.sitio_id)
    if (
        construction is None
        or site is None
        or construction.sitio_id != order.sitio_id
        or construction.revision_sitio != order.revision_sitio
        or construction.estado != "GENERADA"
        or construction.artefacto_id is None
        or not construction.artefacto_id.strip()
        or site.revision_actual != order.revision_sitio
        or site.despliegue_bloqueado_por != order.orden_id
    ):
        raise OutboxOperationStateError("La orden de despliegue no esta disponible para despacho.")
    if order.estado == "PENDIENTE":
        order.estado = "EN_PROCESO"
    elif order.estado != "EN_PROCESO":
        raise OutboxOperationStateError("La orden de despliegue no esta disponible para despacho.")
    return DispatchOperation(
        tipo="DESPLEGAR",
        payload={
            "orden_id": str(order.orden_id),
            "solicitud_id": str(order.solicitud_id),
            "sitio_id": str(order.sitio_id),
            "revision_sitio": order.revision_sitio,
            "artefacto_id": construction.artefacto_id,
        },
    )


def prepare_claimed_delivery(
    session: Session,
    *,
    claim: OutboxClaim,
    now: datetime | None = None,
) -> DispatchOperation:
    """Prepare one current claim and persist the single HTTP attempt before dispatch."""
    prepared_at = _utc_now(now)
    delivery = _get_current_claim(session, claim=claim, now=prepared_at)
    if delivery.tipo == "CONSTRUIR":
        operation = _prepare_construction(session, delivery=delivery)
    elif delivery.tipo == "DESPLEGAR":
        operation = _prepare_deployment(session, delivery=delivery)
    else:
        raise OutboxOperationStateError("El tipo de entrega no es compatible con el despacho.")
    delivery.intentos_envio += 1
    delivery.ultimo_error = None
    outbox_repository.flush(session)
    return operation


def confirm_claimed_delivery(
    session: Session,
    *,
    claim: OutboxClaim,
    now: datetime | None = None,
) -> bool:
    """Mark a current claim delivered without changing a terminal callback result."""
    confirmed_at = _utc_now(now)
    delivery = _get_current_claim(session, claim=claim, now=confirmed_at)
    if delivery.tipo == "CONSTRUIR":
        operation = outbox_repository.lock_construction(session, delivery.referencia_id)
        compatible = operation is not None and operation.estado in {"EN_PROCESO", "GENERADA", "FALLIDA"}
    else:
        operation = outbox_repository.lock_deployment(session, delivery.referencia_id)
        compatible = operation is not None and operation.estado in {"EN_PROCESO", "DESPLEGADA", "FALLIDA"}
    if not compatible:
        raise OutboxOperationStateError("La operacion no puede confirmar la entrega.")
    delivery.estado_entrega = "ENTREGADA"
    delivery.reclamante_id = None
    delivery.reclamada_hasta = None
    delivery.ultimo_error = None
    outbox_repository.flush(session)
    return True


def complete_callback_delivery(
    session: Session,
    *,
    tipo: str,
    referencia_id: UUID,
) -> EntregaPendiente | None:
    """Lock and complete a delivery inside an authenticated terminal callback transaction."""
    delivery = outbox_repository.lock_delivery_for_operation(
        session, tipo=tipo, referencia_id=referencia_id
    )
    if delivery is None:
        return None
    if delivery.estado_entrega == "PENDIENTE":
        delivery.estado_entrega = "ENTREGADA"
        delivery.reclamante_id = None
        delivery.reclamada_hasta = None
        delivery.ultimo_error = None
        outbox_repository.flush(session)
    return delivery


def record_dispatch_error(
    session: Session,
    *,
    claim: OutboxClaim,
    error_code: str,
    now: datetime | None = None,
) -> bool:
    """Record a summarized dispatch outcome only while the original fence is current."""
    delivery = _get_current_claim(session, claim=claim, now=_utc_now(now))
    delivery.ultimo_error = error_code
    outbox_repository.flush(session)
    return True


def schedule_claimed_retry(
    session: Session,
    *,
    claim: OutboxClaim,
    error_code: str,
    delay_seconds: int,
    now: datetime | None = None,
) -> bool:
    """Schedule a later attempt and release only the current fenced claim."""
    if delay_seconds <= 0:
        raise ValueError("El retraso de reintento debe ser positivo.")
    scheduled_at = _utc_now(now)
    delivery = _get_current_claim(session, claim=claim, now=scheduled_at)
    delivery.proximo_envio_en = scheduled_at + timedelta(seconds=delay_seconds)
    delivery.ultimo_error = error_code
    delivery.reclamante_id = None
    delivery.reclamada_hasta = None
    outbox_repository.flush(session)
    return True


def suspend_claimed_delivery(
    session: Session,
    *,
    claim: OutboxClaim,
    reason: str,
    now: datetime | None = None,
) -> bool:
    """Persist a manual intervention marker and release only the current claim."""
    if not reason or is_manual_intervention_error(reason):
        raise ValueError("El motivo de intervencion manual debe ser un codigo interno.")
    delivery = _get_current_claim(session, claim=claim, now=_utc_now(now))
    delivery.ultimo_error = _MANUAL_INTERVENTION_PREFIX + reason
    delivery.reclamante_id = None
    delivery.reclamada_hasta = None
    outbox_repository.flush(session)
    logger.warning(
        "event=outbox_manual_suspended entrega_id=%s tipo=%s referencia_id=%s worker_id=%s fence_version=%s reason=%s",
        claim.entrega_id,
        claim.tipo,
        claim.referencia_id,
        claim.reclamante_id,
        claim.fence_version,
        reason,
    )
    return True


def resume_manual_delivery(
    session: Session,
    *,
    entrega_id: UUID,
    now: datetime | None = None,
) -> bool:
    """Return an explicitly suspended delivery to the safe worker flow."""
    resumed_at = _utc_now(now)
    delivery = outbox_repository.lock_delivery(session, entrega_id)
    if delivery is None or delivery.estado_entrega != "PENDIENTE":
        raise OutboxOperationStateError("La entrega no esta disponible para reanudacion.")
    if delivery.reclamante_id is not None or delivery.reclamada_hasta is not None:
        raise OutboxOperationStateError("La entrega tiene una reclamacion activa.")
    if not is_manual_intervention_error(delivery.ultimo_error):
        raise OutboxOperationStateError("La entrega no esta suspendida para intervencion manual.")
    previous_error = delivery.ultimo_error
    delivery.ultimo_error = "REANUDADA_DESDE_" + previous_error.removeprefix(_MANUAL_INTERVENTION_PREFIX)
    delivery.proximo_envio_en = resumed_at
    outbox_repository.flush(session)
    logger.info(
        "event=outbox_resumed entrega_id=%s tipo=%s referencia_id=%s intentos_envio=%s reason=%s",
        delivery.entrega_id,
        delivery.tipo,
        delivery.referencia_id,
        delivery.intentos_envio,
        previous_error,
    )
    return True


def claimed_delivery_requires_reconciliation(
    session: Session,
    *,
    claim: OutboxClaim,
    now: datetime | None = None,
) -> bool:
    """Classify a current claim without changing its attempt counter or business state."""
    delivery = _get_current_claim(session, claim=claim, now=_utc_now(now))
    if delivery.intentos_envio > 0:
        return True
    if delivery.tipo == "CONSTRUIR":
        operation = outbox_repository.get_construction(session, delivery.referencia_id)
    else:
        operation = outbox_repository.get_deployment(session, delivery.referencia_id)
    return operation is not None and operation.estado == "EN_PROCESO"


def prepare_claimed_reconciliation(
    session: Session,
    *,
    claim: OutboxClaim,
    now: datetime | None = None,
) -> ReconciliationOperation:
    """Validate a current claim without incrementing HTTP delivery attempts."""
    delivery = _get_current_claim(session, claim=claim, now=_utc_now(now))
    if delivery.tipo not in {"CONSTRUIR", "DESPLEGAR"}:
        raise OutboxOperationStateError("El tipo de entrega no es compatible con la reconciliacion.")
    return ReconciliationOperation(tipo=delivery.tipo, referencia_id=delivery.referencia_id)


def apply_claimed_reconciliation(
    session: Session,
    *,
    claim: OutboxClaim,
    status: object,
    now: datetime | None = None,
) -> bool:
    """Persist API 2 evidence only while the same fence and lease remain current."""
    delivery = _get_current_claim(session, claim=claim, now=_utc_now(now))
    estado = getattr(status, "estado")
    if delivery.tipo == "CONSTRUIR":
        request = outbox_repository.lock_construction(session, delivery.referencia_id)
        if request is None:
            raise OutboxOperationStateError("La solicitud de construccion no existe.")
        validate_construction_result_correlation(
            request,
            sitio_id=getattr(status, "sitio_id"),
            revision_sitio=getattr(status, "revision_sitio"),
        )
        if estado in {"PENDIENTE", "EN_PROCESO"}:
            if request.estado == "PENDIENTE":
                request.estado = "EN_PROCESO"
            elif request.estado != "EN_PROCESO":
                raise OutboxOperationStateError("La solicitud de construccion es incompatible con API 2.")
        elif estado in {"GENERADA", "FALLIDA"}:
            if request.estado == "PENDIENTE":
                request.estado = "EN_PROCESO"
            register_construction_result(
                session,
                solicitud_id=request.solicitud_id,
                estado=estado,
                artefacto_id=getattr(status, "artefacto_id"),
                checksum_artefacto=getattr(status, "checksum_artefacto"),
                ultimo_error=getattr(status, "ultimo_error"),
                sitio_id=getattr(status, "sitio_id"),
                revision_sitio=getattr(status, "revision_sitio"),
            )
            if estado == "GENERADA":
                schedule_automatic_deployment(session, solicitud_id=request.solicitud_id)
        else:
            raise OutboxOperationStateError("El estado de construccion de API 2 es invalido.")
    else:
        order = outbox_repository.lock_deployment(session, delivery.referencia_id)
        if order is None:
            raise OutboxOperationStateError("La orden de despliegue no existe.")
        construction = outbox_repository.get_construction(session, order.solicitud_id)
        validate_deployment_result_correlation(
            order,
            construction=construction,
            solicitud_id=getattr(status, "solicitud_id"),
            sitio_id=getattr(status, "sitio_id"),
            revision_sitio=getattr(status, "revision_sitio"),
            artefacto_id=getattr(status, "artefacto_id"),
        )
        if estado in {"PENDIENTE", "EN_PROCESO"}:
            if order.estado == "PENDIENTE":
                order.estado = "EN_PROCESO"
            elif order.estado != "EN_PROCESO":
                raise OutboxOperationStateError("La orden de despliegue es incompatible con API 2.")
        elif estado in {"DESPLEGADA", "FALLIDA"}:
            if order.estado == "PENDIENTE":
                order.estado = "EN_PROCESO"
            register_deployment_result(
                session,
                orden_id=order.orden_id,
                estado=estado,
                despliegue_externo_id=getattr(status, "despliegue_externo_id"),
                ultimo_error=getattr(status, "ultimo_error"),
                solicitud_id=getattr(status, "solicitud_id"),
                sitio_id=getattr(status, "sitio_id"),
                revision_sitio=getattr(status, "revision_sitio"),
                artefacto_id=getattr(status, "artefacto_id"),
                destino_activado=getattr(status, "destino_activado"),
            )
            check_and_deploy_latest_pending_construction(session, sitio_id=order.sitio_id)
        else:
            raise OutboxOperationStateError("El estado de despliegue de API 2 es invalido.")
    delivery.estado_entrega = "ENTREGADA"
    delivery.reclamante_id = None
    delivery.reclamada_hasta = None
    delivery.ultimo_error = None
    outbox_repository.flush(session)
    return True


def process_claimed_reconciliation(
    session_factory: sessionmaker[Session],
    *,
    claim: OutboxClaim,
    dispatcher: object,
    lease_seconds: int = 60,
    now: datetime | None = None,
) -> bool:
    """Reconcile one uncertain delivery before any future resend decision."""
    with session_factory() as session:
        with session.begin():
            operation = prepare_claimed_reconciliation(session, claim=claim, now=now)
    try:
        logger.info(
            "event=outbox_reconcile_started entrega_id=%s tipo=%s referencia_id=%s worker_id=%s fence_version=%s",
            claim.entrega_id,
            claim.tipo,
            claim.referencia_id,
            claim.reclamante_id,
            claim.fence_version,
        )
        status = _run_with_renewed_lease(
            session_factory,
            claim=claim,
            lease_seconds=lease_seconds,
            operation=(lambda: dispatcher.get_generation_status(operation.referencia_id))  # type: ignore[attr-defined]
            if operation.tipo == "CONSTRUIR"
            else (lambda: dispatcher.get_deployment_status(operation.referencia_id)),  # type: ignore[attr-defined]
        )
        if status is None:
            if operation.tipo == "CONSTRUIR":
                raise OutboxRemoteGenerationMissingError("API2_NO_ENCONTRADA")
            raise OutboxOperationStateError("API2_NO_ENCONTRADA")
    except OutboxClaimLostError:
        logger.warning(
            "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=reconcile",
            claim.entrega_id,
            claim.tipo,
            claim.reclamante_id,
            claim.fence_version,
        )
        return False
    except OutboxRemoteGenerationMissingError:
        raise
    except SQLAlchemyError:
        raise
    except Exception as error:
        error_code = getattr(error, "error_code", str(error) if str(error).isupper() else "RECONCILIACION_INCIERTA")
        logger.warning(
            "event=outbox_reconcile_uncertain entrega_id=%s tipo=%s worker_id=%s fence_version=%s error=%s",
            claim.entrega_id,
            claim.tipo,
            claim.reclamante_id,
            claim.fence_version,
            error_code,
        )
        with session_factory() as session:
            with session.begin():
                try:
                    record_dispatch_error(session, claim=claim, error_code=error_code, now=now)
                except OutboxClaimLostError:
                    pass
        return False
    try:
        with session_factory() as session:
            with session.begin():
                completed = apply_claimed_reconciliation(session, claim=claim, status=status, now=now)
        logger.info(
            "event=outbox_reconcile_completed entrega_id=%s tipo=%s worker_id=%s fence_version=%s",
            claim.entrega_id,
            claim.tipo,
            claim.reclamante_id,
            claim.fence_version,
        )
        return completed
    except OutboxClaimLostError:
        logger.warning(
            "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=reconcile_apply",
            claim.entrega_id,
            claim.tipo,
            claim.reclamante_id,
            claim.fence_version,
        )
        return False
    except SQLAlchemyError:
        raise
    except Exception as error:
        with session_factory() as session:
            with session.begin():
                try:
                    record_dispatch_error(session, claim=claim, error_code="RECONCILIACION_CONTRADICTORIA", now=now)
                except OutboxClaimLostError:
                    pass
        return False


def process_claimed_delivery(
    session_factory: sessionmaker[Session],
    *,
    claim: OutboxClaim,
    dispatcher: object,
    lease_seconds: int = 60,
    now: datetime | None = None,
) -> bool:
    """Dispatch one claim using short database transactions around, never during, HTTP."""
    with session_factory() as session:
        with session.begin():
            operation = prepare_claimed_delivery(session, claim=claim, now=now)

    try:
        logger.info(
            "event=outbox_post_started entrega_id=%s tipo=%s referencia_id=%s worker_id=%s fence_version=%s",
            claim.entrega_id,
            claim.tipo,
            claim.referencia_id,
            claim.reclamante_id,
            claim.fence_version,
        )
        _run_with_renewed_lease(
            session_factory,
            claim=claim,
            lease_seconds=lease_seconds,
            operation=(lambda: dispatcher.dispatch_construction(operation.payload))  # type: ignore[attr-defined]
            if operation.tipo == "CONSTRUIR"
            else (lambda: dispatcher.dispatch_deployment(operation.payload)),  # type: ignore[attr-defined]
        )
    except OutboxClaimLostError:
        logger.warning(
            "event=outbox_lease_lost entrega_id=%s tipo=%s worker_id=%s fence_version=%s operation=post",
            claim.entrega_id,
            claim.tipo,
            claim.reclamante_id,
            claim.fence_version,
        )
        return False
    except SQLAlchemyError:
        raise
    except Exception as error:
        error_code = getattr(error, "error_code", "ENVIO_INCIERTO")
        logger.warning(
            "event=outbox_post_uncertain entrega_id=%s tipo=%s worker_id=%s fence_version=%s error=%s",
            claim.entrega_id,
            claim.tipo,
            claim.reclamante_id,
            claim.fence_version,
            error_code,
        )
        with session_factory() as session:
            with session.begin():
                try:
                    record_dispatch_error(session, claim=claim, error_code=error_code, now=now)
                except OutboxClaimLostError:
                    pass
        return False

    logger.info(
        "event=outbox_post_accepted entrega_id=%s tipo=%s worker_id=%s fence_version=%s",
        claim.entrega_id,
        claim.tipo,
        claim.reclamante_id,
        claim.fence_version,
    )
    with session_factory() as session:
        with session.begin():
            try:
                return confirm_claimed_delivery(session, claim=claim, now=now)
            except OutboxClaimLostError:
                delivery = outbox_repository.get_delivery(session, claim.entrega_id)
                return delivery is not None and delivery.estado_entrega == "ENTREGADA"


def _run_with_renewed_lease(
    session_factory: sessionmaker[Session],
    *,
    claim: OutboxClaim,
    lease_seconds: int,
    operation: Callable[[], object],
) -> object:
    """Keep a current fence alive only while an external request is in progress."""
    if lease_seconds <= 0:
        raise ValueError("La duracion del lease debe ser positiva.")

    def renew_current_lease() -> None:
        with session_factory() as session:
            with session.begin():
                renewed = renew_lease(
                    session,
                    entrega_id=claim.entrega_id,
                    worker_id=claim.reclamante_id,
                    fence_version=claim.fence_version,
                    lease_seconds=lease_seconds,
                )
        if renewed is None:
            raise OutboxClaimLostError("La reclamacion de Outbox ya no es vigente.")

    renew_current_lease()
    stop_renewal = Event()
    lost_claim = Event()
    renewal_error: list[SQLAlchemyError] = []

    def renew_until_complete() -> None:
        while not stop_renewal.wait(lease_seconds / 3):
            try:
                renew_current_lease()
            except OutboxClaimLostError:
                lost_claim.set()
                return
            except SQLAlchemyError as error:
                renewal_error.append(error)
                lost_claim.set()
                return

    renewal_thread = Thread(target=renew_until_complete, name="outbox-lease-renewal")
    renewal_thread.start()
    try:
        result = operation()
    finally:
        stop_renewal.set()
        renewal_thread.join()
    if renewal_error:
        raise renewal_error[0]
    if lost_claim.is_set():
        raise OutboxClaimLostError("La reclamacion de Outbox ya no es vigente.")
    return result
