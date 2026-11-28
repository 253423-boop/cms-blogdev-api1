from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EntregaPendiente, OrdenDespliegue, Sitio, SolicitudConstruccion


def find_by_idempotency_key(
    session: Session, *, sitio_id: UUID, clave_idempotencia: UUID
) -> OrdenDespliegue | None:
    return session.scalar(
        select(OrdenDespliegue).where(
            OrdenDespliegue.sitio_id == sitio_id,
            OrdenDespliegue.clave_idempotencia == clave_idempotencia,
        )
    )


def lock_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.scalar(select(Sitio).where(Sitio.sitio_id == sitio_id).with_for_update())


def has_active_order(session: Session, sitio_id: UUID) -> bool:
    return session.scalar(
        select(OrdenDespliegue.orden_id).where(
            OrdenDespliegue.sitio_id == sitio_id,
            OrdenDespliegue.estado.in_({"PENDIENTE", "EN_PROCESO"}),
        )
    ) is not None


def get_construction(session: Session, solicitud_id: UUID) -> SolicitudConstruccion | None:
    return session.get(SolicitudConstruccion, solicitud_id)


def get_order(session: Session, orden_id: UUID) -> OrdenDespliegue | None:
    return session.get(OrdenDespliegue, orden_id)


def get_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.get(Sitio, sitio_id)


def save_order(session: Session, order: OrdenDespliegue, delivery: EntregaPendiente) -> None:
    session.add_all([order, delivery])
    session.flush()


def lock_order(session: Session, orden_id: UUID) -> OrdenDespliegue | None:
    return session.scalar(
        select(OrdenDespliegue).where(OrdenDespliegue.orden_id == orden_id).with_for_update()
    )


def lock_order_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.scalar(select(Sitio).where(Sitio.sitio_id == sitio_id).with_for_update())


def get_latest_generated_construction(
    session: Session, *, sitio_id: UUID, revision_sitio: int
) -> SolicitudConstruccion | None:
    return session.scalar(
        select(SolicitudConstruccion)
        .where(
            SolicitudConstruccion.sitio_id == sitio_id,
            SolicitudConstruccion.revision_sitio == revision_sitio,
            SolicitudConstruccion.estado == "GENERADA",
        )
        .order_by(SolicitudConstruccion.creada_en.desc())
    )


def has_deployment_for_construction(session: Session, solicitud_id: UUID) -> bool:
    return (
        session.scalar(
            select(OrdenDespliegue.orden_id).where(
                OrdenDespliegue.solicitud_id == solicitud_id
            )
        )
        is not None
    )

