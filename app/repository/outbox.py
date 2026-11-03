"""Outbox persistence boundary.

Outbox state mutations intentionally remain orchestrated by the service so each
lease/fence transition and its business-state change stay in one transaction.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.models import EntregaPendiente, OrdenDespliegue, Sitio, SolicitudConstruccion


def lock_eligible_deliveries(
    session: Session, *, claimed_at: datetime, batch_size: int
) -> list[EntregaPendiente]:
    eligible = and_(
        EntregaPendiente.estado_entrega == "PENDIENTE",
        EntregaPendiente.proximo_envio_en <= claimed_at,
        or_(
            EntregaPendiente.ultimo_error.is_(None),
            ~EntregaPendiente.ultimo_error.startswith("INTERVENCION_MANUAL_"),
        ),
        or_(EntregaPendiente.reclamante_id.is_(None), EntregaPendiente.reclamada_hasta <= claimed_at),
    )
    return list(
        session.scalars(
            select(EntregaPendiente)
            .where(eligible)
            .order_by(
                EntregaPendiente.proximo_envio_en,
                EntregaPendiente.creada_en,
                EntregaPendiente.entrega_id,
            )
            .with_for_update(skip_locked=True)
            .limit(batch_size)
        )
    )


def renew_claim(
    session: Session,
    *,
    entrega_id: UUID,
    worker_id: UUID,
    fence_version: int,
    renewed_at: datetime,
    expires_at: datetime,
) -> bool:
    result = session.execute(
        update(EntregaPendiente)
        .where(
            EntregaPendiente.entrega_id == entrega_id,
            EntregaPendiente.estado_entrega == "PENDIENTE",
            EntregaPendiente.reclamante_id == worker_id,
            EntregaPendiente.fence_version == fence_version,
            EntregaPendiente.reclamada_hasta > renewed_at,
        )
        .values(reclamada_hasta=expires_at)
    )
    return result.rowcount == 1


def release_claim(
    session: Session,
    *,
    entrega_id: UUID,
    worker_id: UUID,
    fence_version: int,
    released_at: datetime,
) -> bool:
    result = session.execute(
        update(EntregaPendiente)
        .where(
            EntregaPendiente.entrega_id == entrega_id,
            EntregaPendiente.estado_entrega == "PENDIENTE",
            EntregaPendiente.reclamante_id == worker_id,
            EntregaPendiente.fence_version == fence_version,
            EntregaPendiente.reclamada_hasta > released_at,
        )
        .values(reclamada_hasta=None, reclamante_id=None)
    )
    return result.rowcount == 1


def lock_delivery(session: Session, entrega_id: UUID) -> EntregaPendiente | None:
    return session.scalar(
        select(EntregaPendiente)
        .where(EntregaPendiente.entrega_id == entrega_id)
        .with_for_update()
    )


def lock_delivery_for_operation(
    session: Session, *, tipo: str, referencia_id: UUID
) -> EntregaPendiente | None:
    return session.scalar(
        select(EntregaPendiente)
        .where(EntregaPendiente.tipo == tipo, EntregaPendiente.referencia_id == referencia_id)
        .with_for_update()
    )


def get_delivery(session: Session, entrega_id: UUID) -> EntregaPendiente | None:
    return session.get(EntregaPendiente, entrega_id)


def lock_construction(session: Session, solicitud_id: UUID) -> SolicitudConstruccion | None:
    return session.scalar(
        select(SolicitudConstruccion)
        .where(SolicitudConstruccion.solicitud_id == solicitud_id)
        .with_for_update()
    )


def get_construction(session: Session, solicitud_id: UUID) -> SolicitudConstruccion | None:
    return session.get(SolicitudConstruccion, solicitud_id)


def lock_deployment(session: Session, orden_id: UUID) -> OrdenDespliegue | None:
    return session.scalar(
        select(OrdenDespliegue)
        .where(OrdenDespliegue.orden_id == orden_id)
        .with_for_update()
    )


def get_deployment(session: Session, orden_id: UUID) -> OrdenDespliegue | None:
    return session.get(OrdenDespliegue, orden_id)


def lock_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.scalar(select(Sitio).where(Sitio.sitio_id == sitio_id).with_for_update())


def flush(session: Session) -> None:
    session.flush()
