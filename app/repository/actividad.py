from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.models.actividad import Actividad


def save(session: Session, actividad: Actividad) -> Actividad:
    """Persist an activity record within the current active session."""
    session.add(actividad)
    session.flush()
    return actividad


def list_actividades(
    session: Session,
    *,
    limit: int = 20,
    offset: int = 0,
    sitio_id: UUID | None = None,
    modulo: str | None = None,
    tipo_accion: str | None = None,
) -> tuple[list[Actividad], int]:
    """Retrieve filtered, paginated activities in strict descending chronological order."""
    base_query = select(Actividad)
    count_query = select(func.count(Actividad.actividad_id))

    if sitio_id is not None:
        base_query = base_query.where(Actividad.sitio_id == sitio_id)
        count_query = count_query.where(Actividad.sitio_id == sitio_id)
    if modulo is not None:
        base_query = base_query.where(Actividad.modulo == modulo.upper())
        count_query = count_query.where(Actividad.modulo == modulo.upper())
    if tipo_accion is not None:
        base_query = base_query.where(Actividad.tipo_accion == tipo_accion.upper())
        count_query = count_query.where(Actividad.tipo_accion == tipo_accion.upper())

    total = session.scalar(count_query) or 0
    items = list(
        session.scalars(
            base_query.options(joinedload(Actividad.sitio))
            .order_by(Actividad.creado_en.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return items, total
