from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import HTMLResponse

from app.controllers.dependencies import DatabaseSession, require_admin_session, require_allowed_origin, require_csrf
from app.services.actividad import registrar_actividad
from app.services.auth import AuthenticatedSession
from app.schemas.editorial import (
    CategoriaCreateRequest,
    CategoriaListResponse,
    CategoriaMutationResponse,
    CategoriaResponse,
    CategoriaUpdateRequest,
    PlantillaMutationResponse,
    PlantillaResponse,
    PlantillaUpdateRequest,
    PublicacionCreateRequest,
    PublicacionListResponse,
    PublicacionMutationResponse,
    PublicacionResponse,
    PublicacionUpdateRequest,
    RevisionEsperadaRequest,
    SincronizarMetricasRequest,
    SincronizarMetricasResponse,
    SitioListResponse,
    SitioResponse,
)
from app.services.categorias import (
    UNSET,
    create_category,
    delete_category,
    get_category,
    list_categories,
    update_editorial_category,
)
from app.services.construcciones import schedule_automatic_construction
from app.services.plantillas import get_standard_template, update_standard_template
from app.services.publicaciones import (
    archive_published,
    create_draft,
    get_publication,
    list_publications,
    publish_draft,
    render_publication_preview,
    update_publication,
)
from app.services.sitios import get_site, list_sites, synchronize_site_metrics
from app.core.config import get_settings
from app.integrations.api3_metricas import (
    API3MetricsError,
    fetch_publication_metrics,
    fetch_site_metrics,
)
from app.integrations.api3_sync import API3SyncError


router = APIRouter(tags=["Editorial"])
_MutationDependencies = [Depends(require_allowed_origin)]


@router.get("/sitios", response_model=SitioListResponse)
def list_sites_endpoint(
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> SitioListResponse:
    return SitioListResponse(items=list_sites(database))


@router.get("/sitios/{id}", response_model=SitioResponse)
def get_site_endpoint(
    id: UUID,
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> SitioResponse:
    return SitioResponse.model_validate(get_site(database, id))


@router.get("/sitios/{sitio_id}/metricas", responses={401: {}, 404: {}, 422: {}, 502: {}, 503: {}})
def get_metrics_endpoint(
    sitio_id: UUID,
    database: DatabaseSession,
    periodo_inicio: datetime | None = Query(default=None),
    periodo_fin: datetime | None = Query(default=None),
    _: object = Depends(require_admin_session),
) -> dict[str, object]:
    get_site(database, sitio_id)
    inicio, fin = _metric_period(periodo_inicio, periodo_fin)
    try:
        metrics = fetch_site_metrics(
            settings=get_settings(), sitio_id=sitio_id, inicio=inicio, fin=fin
        )
    except API3MetricsError as error:
        raise HTTPException(status_code=error.status_code, detail={"codigo": "METRICAS_NO_DISPONIBLES", "mensaje": "Las metricas no estan disponibles."}) from error
    return _metric_response(sitio_id, inicio, fin, metrics)


@router.get(
    "/sitios/{sitio_id}/publicaciones/{publicacion_id}/metricas",
    responses={401: {}, 404: {}, 422: {}, 502: {}, 503: {}},
)
def get_publication_metrics_endpoint(
    sitio_id: UUID,
    publicacion_id: UUID,
    database: DatabaseSession,
    periodo_inicio: datetime | None = Query(default=None),
    periodo_fin: datetime | None = Query(default=None),
    _: object = Depends(require_admin_session),
) -> dict[str, object]:
    get_site(database, sitio_id)
    publication = get_publication(database, publicacion_id)
    if publication.sitio_id != sitio_id:
        raise HTTPException(status_code=404, detail="Not Found")
    inicio, fin = _metric_period(periodo_inicio, periodo_fin)
    try:
        metrics = fetch_publication_metrics(
            settings=get_settings(),
            sitio_id=sitio_id,
            publicacion_id=publicacion_id,
            inicio=inicio,
            fin=fin,
        )
    except API3MetricsError as error:
        raise HTTPException(status_code=error.status_code, detail={"codigo": "METRICAS_NO_DISPONIBLES", "mensaje": "Las metricas no estan disponibles."}) from error
    return _metric_response(sitio_id, inicio, fin, metrics, publicacion_id)


@router.post(
    "/sitios/{sitio_id}/metricas/sincronizar",
    response_model=SincronizarMetricasResponse,
    status_code=status.HTTP_200_OK,
    dependencies=_MutationDependencies,
    responses={
        400: {},
        401: {},
        403: {},
        404: {},
        409: {},
        422: {},
        502: {},
        503: {},
    },
)
async def sync_metrics_endpoint(
    sitio_id: UUID,
    database: DatabaseSession,
    _: object = Depends(require_csrf),
    payload: SincronizarMetricasRequest | None = None,
) -> SincronizarMetricasResponse:
    req = payload or SincronizarMetricasRequest()
    try:
        result = await synchronize_site_metrics(
            session=database,
            sitio_id=sitio_id,
            settings=get_settings(),
            source=req.source,
            start_date=req.start_date,
            end_date=req.end_date,
        )
    except API3SyncError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"codigo": error.codigo, "mensaje": error.mensaje},
        ) from error
    return SincronizarMetricasResponse.model_validate(result)


def _metric_period(
    periodo_inicio: datetime | None, periodo_fin: datetime | None
) -> tuple[datetime, datetime]:
    if (periodo_inicio is None) != (periodo_fin is None):
        raise HTTPException(status_code=422, detail={"codigo": "PERIODO_INVALIDO", "mensaje": "Debe indicar ambos extremos del periodo."})
    now = datetime.now(timezone.utc)
    inicio = periodo_inicio or now - timedelta(days=30)
    fin = periodo_fin or now
    if inicio.tzinfo is None or fin.tzinfo is None or inicio.utcoffset() != timedelta(0) or fin.utcoffset() != timedelta(0) or inicio >= fin or fin - inicio > timedelta(days=90) or inicio < now - timedelta(days=90):
        raise HTTPException(status_code=422, detail={"codigo": "PERIODO_INVALIDO", "mensaje": "El periodo debe ser UTC, ordenado y dentro de los ultimos 90 dias."})
    return inicio, fin


def _metric_response(
    sitio_id: UUID,
    inicio: datetime,
    fin: datetime,
    metrics: list,
    publicacion_id: UUID | None = None,
) -> dict[str, object]:
    response: dict[str, object] = {
        "sitio_id": sitio_id,
        "periodo_inicio": inicio,
        "periodo_fin": fin,
        "metricas": [metric.model_dump(mode="json") for metric in metrics],
    }
    if publicacion_id is not None:
        response["publicacion_id"] = publicacion_id
    return response


@router.get("/categorias", response_model=CategoriaListResponse)
def list_categories_endpoint(
    sitio_id: UUID,
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> CategoriaListResponse:
    return CategoriaListResponse(items=list_categories(database, sitio_id))


@router.get("/categorias/{id}", response_model=CategoriaResponse)
def get_category_endpoint(
    id: UUID,
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> CategoriaResponse:
    return CategoriaResponse.model_validate(get_category(database, id))


@router.post(
    "/categorias",
    response_model=CategoriaResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=_MutationDependencies,
)
def create_category_endpoint(
    payload: CategoriaCreateRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> CategoriaResponse:
    category = create_category(database, **payload.model_dump())
    registrar_actividad(
        database,
        tipo_accion="CATEGORIA_CREADA",
        modulo="CATEGORIAS",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=category.sitio_id,
        recurso_id=category.categoria_id,
        recurso_nombre=category.nombre,
        metadatos={"slug": category.slug},
    )
    database.commit()
    return CategoriaResponse.model_validate(category)


@router.patch(
    "/categorias/{id}",
    response_model=CategoriaMutationResponse,
    dependencies=_MutationDependencies,
)
def update_category_endpoint(
    id: UUID,
    payload: CategoriaUpdateRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> CategoriaMutationResponse:
    fields = payload.model_fields_set
    category, revision_sitio, nueva_revision = update_editorial_category(
        database,
        categoria_id=id,
        revision_esperada=payload.revision_esperada,
        nombre=payload.nombre if "nombre" in fields else UNSET,
        slug=payload.slug if "slug" in fields else UNSET,
        descripcion=payload.descripcion if "descripcion" in fields else UNSET,
    )
    if nueva_revision:
        schedule_automatic_construction(
            database,
            sitio_id=category.sitio_id,
            revision_sitio=revision_sitio,
            solicitada_por=authenticated.usuario.usuario_id,
        )
    registrar_actividad(
        database,
        tipo_accion="CATEGORIA_ACTUALIZADA",
        modulo="CATEGORIAS",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=category.sitio_id,
        recurso_id=category.categoria_id,
        recurso_nombre=category.nombre,
        metadatos={"revision_sitio": revision_sitio, "campos": list(fields)},
    )
    database.commit()
    return CategoriaMutationResponse(
        categoria=CategoriaResponse.model_validate(category), revision_sitio=revision_sitio
    )


@router.delete("/categorias/{id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_MutationDependencies)
def delete_category_endpoint(
    id: UUID,
    revision_esperada: int,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> Response:
    category = get_category(database, id)
    sitio_id = category.sitio_id
    nombre_categoria = category.nombre
    delete_category(database, categoria_id=id, revision_esperada=revision_esperada)
    registrar_actividad(
        database,
        tipo_accion="CATEGORIA_ELIMINADA",
        modulo="CATEGORIAS",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=sitio_id,
        recurso_id=id,
        recurso_nombre=nombre_categoria,
    )
    database.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/publicaciones", response_model=PublicacionListResponse)
def list_publications_endpoint(
    sitio_id: UUID,
    database: DatabaseSession,
    estado: Literal["BORRADOR", "PUBLICADA", "ARCHIVADA"] | None = None,
    categoria_id: UUID | None = None,
    _: object = Depends(require_admin_session),
) -> PublicacionListResponse:
    return PublicacionListResponse(
        items=list_publications(database, sitio_id=sitio_id, estado=estado, categoria_id=categoria_id)
    )


@router.get("/publicaciones/{id}", response_model=PublicacionResponse)
def get_publication_endpoint(
    id: UUID,
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> PublicacionResponse:
    return PublicacionResponse.model_validate(get_publication(database, id))


@router.get("/publicaciones/{id}/preview", response_class=HTMLResponse)
def preview_publication_endpoint(
    id: UUID,
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> HTMLResponse:
    return HTMLResponse(
        content=render_publication_preview(database, id),
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
                "script-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'"
            ),
        },
    )


@router.post(
    "/publicaciones",
    response_model=PublicacionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=_MutationDependencies,
)
def create_publication_endpoint(
    payload: PublicacionCreateRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> PublicacionResponse:
    publication = create_draft(database, **payload.model_dump())
    registrar_actividad(
        database,
        tipo_accion="BORRADOR_CREADO",
        modulo="BORRADORES",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=publication.sitio_id,
        recurso_id=publication.publicacion_id,
        recurso_nombre=publication.titulo or "Sin título",
        metadatos={"slug": publication.slug, "estado": publication.estado},
    )
    database.commit()
    return PublicacionResponse.model_validate(publication)


@router.patch(
    "/publicaciones/{id}",
    response_model=PublicacionMutationResponse,
    dependencies=_MutationDependencies,
)
def update_publication_endpoint(
    id: UUID,
    payload: PublicacionUpdateRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> PublicacionMutationResponse:
    fields = payload.model_fields_set
    publication, revision_sitio = update_publication(
        database,
        publicacion_id=id,
        revision_esperada=payload.revision_esperada,
        titulo=payload.titulo if "titulo" in fields else UNSET,
        slug=payload.slug if "slug" in fields else UNSET,
        contenido=payload.contenido if "contenido" in fields else UNSET,
        imagen_portada=payload.imagen_portada if "imagen_portada" in fields else UNSET,
        categoria_id=payload.categoria_id if "categoria_id" in fields else UNSET,
    )
    construction_id: UUID | None = None
    if publication.estado == "PUBLICADA":
        construction, _ = schedule_automatic_construction(
            database,
            sitio_id=publication.sitio_id,
            revision_sitio=revision_sitio,
            solicitada_por=authenticated.usuario.usuario_id,
        )
        construction_id = construction.solicitud_id

    tipo_accion = "BORRADOR_ACTUALIZADO" if publication.estado == "BORRADOR" else "PUBLICACION_ACTUALIZADA"
    modulo = "BORRADORES" if publication.estado == "BORRADOR" else "PUBLICACIONES"
    metadatos = {"revision_sitio": revision_sitio, "campos": list(fields)}
    if construction_id is not None:
        metadatos["solicitud_construccion_id"] = str(construction_id)

    registrar_actividad(
        database,
        tipo_accion=tipo_accion,
        modulo=modulo,
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=publication.sitio_id,
        recurso_id=publication.publicacion_id,
        recurso_nombre=publication.titulo or "Sin título",
        metadatos=metadatos,
    )
    database.commit()
    return PublicacionMutationResponse(
        publicacion=PublicacionResponse.model_validate(publication),
        revision_sitio=revision_sitio,
        solicitud_construccion_id=construction_id,
    )


@router.post(
    "/publicaciones/{id}/publicar",
    response_model=PublicacionMutationResponse,
    dependencies=_MutationDependencies,
)
def publish_publication_endpoint(
    id: UUID,
    payload: RevisionEsperadaRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> PublicacionMutationResponse:
    publication, revision_sitio = publish_draft(
        database, publicacion_id=id, revision_esperada=payload.revision_esperada
    )
    construction, _ = schedule_automatic_construction(
        database,
        sitio_id=publication.sitio_id,
        revision_sitio=revision_sitio,
        solicitada_por=authenticated.usuario.usuario_id,
    )
    registrar_actividad(
        database,
        tipo_accion="PUBLICACION_PUBLICADA",
        modulo="PUBLICACIONES",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=publication.sitio_id,
        recurso_id=publication.publicacion_id,
        recurso_nombre=publication.titulo or "Sin título",
        metadatos={
            "revision_sitio": revision_sitio,
            "slug": publication.slug,
            "solicitud_construccion_id": str(construction.solicitud_id),
        },
    )
    database.commit()
    return PublicacionMutationResponse(
        publicacion=PublicacionResponse.model_validate(publication),
        revision_sitio=revision_sitio,
        solicitud_construccion_id=construction.solicitud_id,
    )


@router.post(
    "/publicaciones/{id}/archivar",
    response_model=PublicacionMutationResponse,
    dependencies=_MutationDependencies,
)
def archive_publication_endpoint(
    id: UUID,
    payload: RevisionEsperadaRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> PublicacionMutationResponse:
    publication, revision_sitio = archive_published(
        database, publicacion_id=id, revision_esperada=payload.revision_esperada
    )
    construction, _ = schedule_automatic_construction(
        database,
        sitio_id=publication.sitio_id,
        revision_sitio=revision_sitio,
        solicitada_por=authenticated.usuario.usuario_id,
    )
    registrar_actividad(
        database,
        tipo_accion="PUBLICACION_ARCHIVADA",
        modulo="PUBLICACIONES",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=publication.sitio_id,
        recurso_id=publication.publicacion_id,
        recurso_nombre=publication.titulo or "Sin título",
        metadatos={
            "revision_sitio": revision_sitio,
            "solicitud_construccion_id": str(construction.solicitud_id),
        },
    )
    database.commit()
    return PublicacionMutationResponse(
        publicacion=PublicacionResponse.model_validate(publication),
        revision_sitio=revision_sitio,
        solicitud_construccion_id=construction.solicitud_id,
    )


@router.get("/plantillas/estandar", response_model=PlantillaResponse)
def get_standard_template_endpoint(
    database: DatabaseSession,
    _: object = Depends(require_admin_session),
) -> PlantillaResponse:
    return PlantillaResponse.model_validate(get_standard_template(database))


@router.patch(
    "/plantillas/estandar",
    response_model=PlantillaMutationResponse,
    dependencies=_MutationDependencies,
)
def update_standard_template_endpoint(
    payload: PlantillaUpdateRequest,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> PlantillaMutationResponse:
    template, revisions = update_standard_template(
        database,
        revision_esperada=payload.revision_esperada,
        estructura=payload.estructura.model_dump(),
    )
    for revision in revisions:
        schedule_automatic_construction(
            database,
            sitio_id=revision.sitio_id,
            revision_sitio=revision.revision_sitio,
            solicitada_por=authenticated.usuario.usuario_id,
        )
    registrar_actividad(
        database,
        tipo_accion="PLANTILLA_ACTUALIZADA",
        modulo="PLANTILLA",
        usuario_id=authenticated.usuario.usuario_id,
        usuario_email=authenticated.usuario.email,
        sitio_id=None,
        recurso_id=template.plantilla_id,
        recurso_nombre=template.nombre,
        metadatos={"revisiones_sitio_afectadas": [r.revision_sitio for r in revisions]},
    )
    database.commit()
    return PlantillaMutationResponse(
        plantilla=PlantillaResponse.model_validate(template),
        revisiones_sitio_afectadas=[
            {"sitio_id": revision.sitio_id, "revision_sitio": revision.revision_sitio}
            for revision in revisions
        ],
    )
