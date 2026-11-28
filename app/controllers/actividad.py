from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.controllers.dependencies import DatabaseSession, require_admin_session
from app.schemas.actividad import ActividadItem, ActividadListResponse
from app.services.actividad import consultar_actividades
from app.services.auth import AuthenticatedSession

router = APIRouter(tags=["Actividad"])


@router.get(
    "/actividad",
    response_model=ActividadListResponse,
    summary="Historial de actividad administrativa",
    responses={401: {"description": "No autenticado"}},
)
def get_actividades_endpoint(
    database: DatabaseSession,
    limit: int = Query(20, ge=1, le=100, description="Límite de registros a devolver"),
    offset: int = Query(0, ge=0, description="Desplazamiento para paginación"),
    sitio_id: UUID | None = Query(None, description="Filtrar por identificador de sitio"),
    modulo: str | None = Query(None, description="Filtrar por módulo"),
    tipo_accion: str | None = Query(None, description="Filtrar por tipo de acción"),
    _: AuthenticatedSession = Depends(require_admin_session),
) -> ActividadListResponse:
    """Consulta paginada del registro cronológico de eventos administrativos."""
    items, total = consultar_actividades(
        database,
        limit=limit,
        offset=offset,
        sitio_id=sitio_id,
        modulo=modulo,
        tipo_accion=tipo_accion,
    )
    return ActividadListResponse(
        items=[
            ActividadItem(
                actividad_id=act.actividad_id,
                sitio_id=act.sitio_id,
                sitio_nombre=act.sitio.nombre if act.sitio else None,
                usuario_id=act.usuario_id,
                usuario_email=act.usuario_email or (act.usuario.email if act.usuario else None),
                tipo_accion=act.tipo_accion,
                modulo=act.modulo,
                recurso_id=act.recurso_id,
                recurso_nombre=act.recurso_nombre,
                estado_resultado=act.estado_resultado,
                metadatos=act.metadatos or {},
                creado_en=act.creado_en,
            )
            for act in items
        ],
        total=total,
        limit=limit,
        offset=offset,
    )
