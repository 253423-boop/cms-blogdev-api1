import copy
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.actividad import Actividad
from app.repository import actividad as actividad_repository

SENSITIVE_KEY_SUBSTRINGS = ("password", "hash", "token", "secret", "cookie", "auth", "credential")


def _sanitize_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Strip any potentially sensitive fields before persisting audit metadata."""
    if not metadata:
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in metadata.items():
        lower_key = str(key).lower()
        if any(substr in lower_key for substr in SENSITIVE_KEY_SUBSTRINGS):
            continue
        if isinstance(value, dict):
            cleaned[key] = _sanitize_metadata(value)
        elif isinstance(value, (list, tuple)):
            cleaned[key] = [
                _sanitize_metadata(item) if isinstance(item, dict) else item
                for item in value
            ]
        elif isinstance(value, UUID):
            cleaned[key] = str(value)
        else:
            cleaned[key] = value
    return cleaned


def registrar_actividad(
    session: Session,
    *,
    tipo_accion: str,
    modulo: str,
    usuario_id: UUID | None,
    usuario_email: str | None = None,
    sitio_id: UUID | None = None,
    recurso_id: str | UUID | None = None,
    recurso_nombre: str | None = None,
    estado_resultado: str = "EXITO",
    metadatos: dict[str, Any] | None = None,
) -> Actividad:
    """Record an audit activity event in the current transaction."""
    sanitized_metadata = _sanitize_metadata(metadatos)
    normalized_recurso_id = str(recurso_id) if recurso_id is not None else None

    actividad = Actividad(
        tipo_accion=tipo_accion.upper(),
        modulo=modulo.upper(),
        usuario_id=usuario_id,
        usuario_email=usuario_email,
        sitio_id=sitio_id,
        recurso_id=normalized_recurso_id,
        recurso_nombre=recurso_nombre,
        estado_resultado=estado_resultado.upper(),
        metadatos=sanitized_metadata,
    )
    return actividad_repository.save(session, actividad)


def consultar_actividades(
    session: Session,
    *,
    limit: int = 20,
    offset: int = 0,
    sitio_id: UUID | None = None,
    modulo: str | None = None,
    tipo_accion: str | None = None,
) -> tuple[list[Actividad], int]:
    """Retrieve paginated and filtered activity records."""
    safe_limit = max(1, min(limit, 100))
    safe_offset = max(0, offset)
    return actividad_repository.list_actividades(
        session,
        limit=safe_limit,
        offset=safe_offset,
        sitio_id=sitio_id,
        modulo=modulo,
        tipo_accion=tipo_accion,
    )
