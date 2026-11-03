from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EntregaPendiente, RevisionSitio, Sitio, SolicitudConstruccion


def find_by_idempotency_key(
    session: Session, *, sitio_id: UUID, clave_idempotencia: UUID
) -> SolicitudConstruccion | None:
    return session.scalar(
        select(SolicitudConstruccion).where(
            SolicitudConstruccion.sitio_id == sitio_id,
            SolicitudConstruccion.clave_idempotencia == clave_idempotencia,
        )
    )


def lock_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.scalar(select(Sitio).where(Sitio.sitio_id == sitio_id).with_for_update())


def get_revision(session: Session, *, sitio_id: UUID, revision_sitio: int) -> RevisionSitio | None:
    return session.get(RevisionSitio, (sitio_id, revision_sitio))


def save_request(session: Session, request: SolicitudConstruccion, delivery: EntregaPendiente) -> None:
    session.add_all([request, delivery])
    session.flush()


def lock_request(session: Session, solicitud_id: UUID) -> SolicitudConstruccion | None:
    return session.scalar(
        select(SolicitudConstruccion)
        .where(SolicitudConstruccion.solicitud_id == solicitud_id)
        .with_for_update()
    )
