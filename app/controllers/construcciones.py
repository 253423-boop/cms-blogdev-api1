from typing import Annotated
from uuid import UUID
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response, status
from pydantic import StringConstraints

from app.controllers.dependencies import (
    DatabaseSession,
    api2_service_bearer,
    require_admin_session,
    require_allowed_origin,
    require_api2_service,
    require_api3_metrics_resolver,
    require_csrf,
)
from app.schemas.construcciones import (
    ConstruccionCreateRequest,
    AccesoPreviewResponse,
    ExportacionRevisionResponse,
    ResultadoConstruccionRequest,
    SolicitudConstruccionResponse,
)
from app.schemas.metricas import ResolverUrlsRequest, ResolverUrlsResponse
from app.schemas.errors import RestErrorResponse
from app.services.actividad import registrar_actividad
from app.services.auth import AuthenticatedSession
from app.services.construcciones import register_construction_result, request_construction
from app.services.despliegues import schedule_automatic_deployment
from app.services.outbox import complete_callback_delivery
from app.services.errors import InvalidStateError, NotFoundError, ValidationError
from app.models import SolicitudConstruccion
from app.core.config import get_settings
from app.services.preview import PreviewConfigurationError, create_preview_token, get_previewable_construction
from app.services.revisiones import get_public_revision
from app.services.metric_url_resolver import resolve_publication_urls


router = APIRouter(tags=["Construcciones"])
IdempotencyKey = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"),
]


@router.post("/interno/metricas/resolver-urls", response_model=ResolverUrlsResponse)
def resolve_metric_urls_endpoint(
    payload: ResolverUrlsRequest,
    database: DatabaseSession,
    _: None = Depends(require_api3_metrics_resolver),
) -> ResolverUrlsResponse:
    publication_ids = resolve_publication_urls(database, payload.sitio_id, payload.urls)
    return ResolverUrlsResponse(
        sitio_id=payload.sitio_id,
        resoluciones=[
            {"url": url, "publicacion_id": publication_id}
            for url, publication_id in zip(payload.urls, publication_ids, strict=True)
        ],
    )


@router.post(
    "/sitios/{sitio_id}/construcciones",
    response_model=SolicitudConstruccionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_allowed_origin)],
    responses={
        200: {"model": SolicitudConstruccionResponse, "description": "Reintento idempotente."},
        401: {"model": RestErrorResponse},
        403: {"model": RestErrorResponse},
        404: {"model": RestErrorResponse},
        409: {"model": RestErrorResponse},
    },
)
def create_construction_endpoint(
    sitio_id: UUID,
    payload: ConstruccionCreateRequest,
    response: Response,
    database: DatabaseSession,
    idempotency_key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> SolicitudConstruccionResponse:
    construction, created = request_construction(
        database,
        sitio_id=sitio_id,
        revision_sitio=payload.revision_sitio,
        solicitada_por=authenticated.usuario.usuario_id,
        clave_idempotencia=UUID(idempotency_key),
    )
    if created:
        registrar_actividad(
            database,
            tipo_accion="CONSTRUCCION_SOLICITADA",
            modulo="DESPLIEGUE",
            usuario_id=authenticated.usuario.usuario_id,
            usuario_email=authenticated.usuario.email,
            sitio_id=sitio_id,
            recurso_id=construction.solicitud_id,
            recurso_nombre=f"Compilación rev. {construction.revision_sitio}",
            metadatos={"revision_sitio": construction.revision_sitio, "estado": construction.estado},
        )
    database.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return SolicitudConstruccionResponse.model_validate(construction)


@router.get(
    "/construcciones/{solicitud_id}",
    response_model=SolicitudConstruccionResponse,
    responses={401: {"model": RestErrorResponse}, 404: {"model": RestErrorResponse}},
)
def get_construction_endpoint(
    solicitud_id: UUID,
    database: DatabaseSession,
    _: AuthenticatedSession = Depends(require_admin_session),
) -> SolicitudConstruccionResponse:
    construction = database.get(SolicitudConstruccion, solicitud_id)
    if construction is None:
        raise NotFoundError("La solicitud de construccion no existe.")
    return SolicitudConstruccionResponse.model_validate(construction)


@router.post(
    "/construcciones/{solicitud_id}/acceso-preview",
    response_model=AccesoPreviewResponse,
    dependencies=[Depends(require_allowed_origin)],
    responses={
        401: {"model": RestErrorResponse},
        403: {"model": RestErrorResponse},
        404: {"model": RestErrorResponse},
        409: {"model": RestErrorResponse},
        503: {"model": RestErrorResponse},
    },
)
async def create_preview_access_endpoint(
    solicitud_id: UUID,
    request: Request,
    database: DatabaseSession,
    _: AuthenticatedSession = Depends(require_csrf),
) -> AccesoPreviewResponse:
    if await request.body():
        raise ValidationError("El cuerpo debe estar vacio.")
    settings = get_settings()
    try:
        construction = get_previewable_construction(database, solicitud_id=solicitud_id)
        assert construction.artefacto_id is not None
        token, expires_at = create_preview_token(
            solicitud_id=construction.solicitud_id,
            artefacto_id=construction.artefacto_id,
            now=datetime.now(timezone.utc),
            settings=settings,
        )
    except PreviewConfigurationError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={"codigo": "SERVICIO_PREVIEW_NO_DISPONIBLE", "mensaje": "La previsualizacion no esta disponible."}) from error
    except InvalidStateError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"codigo": "ESTADO_INVALIDO", "mensaje": str(error)}) from error
    return AccesoPreviewResponse(url_preview=f"{settings.preview_origin}/acceso/{token}", vence_en=expires_at)


@router.get(
    "/sitios/{sitio_id}/revisiones/{revision}/exportacion",
    response_model=ExportacionRevisionResponse,
    responses={
        401: {
            "model": RestErrorResponse,
            "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
        },
        403: {"model": RestErrorResponse},
        404: {"model": RestErrorResponse},
    },
)
def export_public_revision_endpoint(
    sitio_id: UUID,
    revision: Annotated[int, Path(ge=0)],
    response: Response,
    database: DatabaseSession,
    _: None = Depends(require_api2_service),
) -> ExportacionRevisionResponse:
    public_revision = get_public_revision(database, sitio_id=sitio_id, revision_sitio=revision)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return ExportacionRevisionResponse(
        snapshot_publico=public_revision.snapshot_publico,
        checksum_snapshot=public_revision.checksum_snapshot,
    )


@router.post(
    "/interno/construcciones/{solicitud_id}/resultado",
    response_model=SolicitudConstruccionResponse,
    responses={
        401: {"model": RestErrorResponse},
        403: {"model": RestErrorResponse},
        404: {"model": RestErrorResponse},
        409: {"model": RestErrorResponse},
    },
)
def register_construction_result_endpoint(
    solicitud_id: UUID,
    payload: ResultadoConstruccionRequest,
    database: DatabaseSession,
    _: None = Depends(require_api2_service),
) -> SolicitudConstruccionResponse:
    construction, _ = register_construction_result(
        database,
        solicitud_id=solicitud_id,
        estado=payload.estado,
        artefacto_id=payload.artefacto_id,
        checksum_artefacto=payload.checksum_artefacto,
        ultimo_error=payload.ultimo_error,
        sitio_id=payload.sitio_id,
        revision_sitio=payload.revision_sitio,
    )
    complete_callback_delivery(database, tipo="CONSTRUIR", referencia_id=solicitud_id)
    if construction.estado == "GENERADA":
        registrar_actividad(
            database,
            tipo_accion="CONSTRUCCION_COMPLETADA",
            modulo="DESPLIEGUE",
            usuario_id=None,
            usuario_email="sistema",
            sitio_id=construction.sitio_id,
            recurso_id=construction.solicitud_id,
            recurso_nombre=f"Compilación rev. {construction.revision_sitio}",
            metadatos={"revision_sitio": construction.revision_sitio, "estado": "GENERADA"},
            estado_resultado="EXITO",
        )
        schedule_automatic_deployment(database, solicitud_id=construction.solicitud_id)
    elif construction.estado == "FALLIDA":
        registrar_actividad(
            database,
            tipo_accion="CONSTRUCCION_FALLIDA",
            modulo="DESPLIEGUE",
            usuario_id=None,
            usuario_email="sistema",
            sitio_id=construction.sitio_id,
            recurso_id=construction.solicitud_id,
            recurso_nombre=f"Compilación rev. {construction.revision_sitio}",
            metadatos={"revision_sitio": construction.revision_sitio, "estado": "FALLIDA", "error": construction.ultimo_error},
            estado_resultado="ERROR",
        )
    database.commit()
    return SolicitudConstruccionResponse.model_validate(construction)
