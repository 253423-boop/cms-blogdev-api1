from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from pydantic import StringConstraints

from app.controllers.dependencies import DatabaseSession, require_admin_session, require_allowed_origin, require_api2_service, require_csrf
from app.models import OrdenDespliegue
from app.schemas.despliegues import AutorizacionDespliegueResponse, OrdenDespliegueCreateRequest, OrdenDespliegueResponse, ResultadoDespliegueRequest
from app.schemas.errors import RestErrorResponse
from app.services.actividad import registrar_actividad
from app.services.auth import AuthenticatedSession
from app.services.despliegues import (
    check_and_deploy_latest_pending_construction,
    get_deployment_authorization,
    register_deployment_result,
    request_deployment,
)
from app.services.outbox import complete_callback_delivery
from app.services.errors import InvalidStateError, NotFoundError


router = APIRouter(tags=["Despliegues"])
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")]


@router.post(
    "/sitios/{sitio_id}/despliegues",
    response_model=OrdenDespliegueResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_allowed_origin)],
    responses={200: {"model": OrdenDespliegueResponse}, 401: {"model": RestErrorResponse}, 403: {"model": RestErrorResponse}, 404: {"model": RestErrorResponse}, 409: {"model": RestErrorResponse}},
)
def create_deployment_endpoint(
    sitio_id: UUID,
    payload: OrdenDespliegueCreateRequest,
    response: Response,
    database: DatabaseSession,
    idempotency_key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> OrdenDespliegueResponse:
    try:
        order, created = request_deployment(database, sitio_id=sitio_id, solicitud_id=payload.solicitud_id, revision_sitio=payload.revision_sitio, autorizada_por=authenticated.usuario.usuario_id, clave_idempotencia=UUID(idempotency_key))
    except InvalidStateError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"codigo": "ESTADO_INVALIDO", "mensaje": str(error)}) from error
    if created:
        registrar_actividad(
            database,
            tipo_accion="DESPLIEGUE_SOLICITADO",
            modulo="DESPLIEGUE",
            usuario_id=authenticated.usuario.usuario_id,
            usuario_email=authenticated.usuario.email,
            sitio_id=sitio_id,
            recurso_id=order.orden_id,
            recurso_nombre=f"Despliegue rev. {order.revision_sitio}",
            metadatos={"revision_sitio": order.revision_sitio, "solicitud_id": str(order.solicitud_id), "estado": order.estado},
        )
    database.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return OrdenDespliegueResponse.model_validate(order)


@router.get("/despliegues/{orden_id}", response_model=OrdenDespliegueResponse, responses={401: {"model": RestErrorResponse}, 404: {"model": RestErrorResponse}})
def get_deployment_endpoint(orden_id: UUID, database: DatabaseSession, _: AuthenticatedSession = Depends(require_admin_session)) -> OrdenDespliegueResponse:
    order = database.get(OrdenDespliegue, orden_id)
    if order is None:
        raise NotFoundError("La orden de despliegue no existe.")
    return OrdenDespliegueResponse.model_validate(order)


@router.get("/interno/despliegues/{orden_id}/autorizacion", response_model=AutorizacionDespliegueResponse, responses={401: {"model": RestErrorResponse}, 403: {"model": RestErrorResponse}, 404: {"model": RestErrorResponse}})
def deployment_authorization_endpoint(orden_id: UUID, database: DatabaseSession, _: None = Depends(require_api2_service)) -> AutorizacionDespliegueResponse:
    order, artifact_id, authorized = get_deployment_authorization(database, orden_id=orden_id)
    return AutorizacionDespliegueResponse(orden_id=order.orden_id, sitio_id=order.sitio_id, revision_sitio=order.revision_sitio, artefacto_id=artifact_id, autorizado=authorized)


@router.post("/interno/despliegues/{orden_id}/resultado", response_model=OrdenDespliegueResponse, responses={401: {"model": RestErrorResponse}, 403: {"model": RestErrorResponse}, 404: {"model": RestErrorResponse}, 409: {"model": RestErrorResponse}})
def deployment_result_endpoint(orden_id: UUID, payload: ResultadoDespliegueRequest, database: DatabaseSession, _: None = Depends(require_api2_service)) -> OrdenDespliegueResponse:
    order, _ = register_deployment_result(
        database,
        orden_id=orden_id,
        estado=payload.estado,
        despliegue_externo_id=payload.despliegue_externo_id,
        ultimo_error=payload.ultimo_error,
        solicitud_id=payload.solicitud_id,
        sitio_id=payload.sitio_id,
        revision_sitio=payload.revision_sitio,
        artefacto_id=payload.artefacto_id,
        destino_activado=str(payload.destino_activado) if payload.destino_activado is not None else None,
    )
    complete_callback_delivery(database, tipo="DESPLEGAR", referencia_id=orden_id)
    if order.estado == "DESPLEGADA":
        registrar_actividad(
            database,
            tipo_accion="DESPLIEGUE_COMPLETADO",
            modulo="DESPLIEGUE",
            usuario_id=None,
            usuario_email="sistema",
            sitio_id=order.sitio_id,
            recurso_id=order.orden_id,
            recurso_nombre=f"Despliegue rev. {order.revision_sitio}",
            metadatos={"revision_sitio": order.revision_sitio, "estado": "DESPLEGADA"},
            estado_resultado="EXITO",
        )
    elif order.estado == "FALLIDO":
        registrar_actividad(
            database,
            tipo_accion="DESPLIEGUE_FALLIDO",
            modulo="DESPLIEGUE",
            usuario_id=None,
            usuario_email="sistema",
            sitio_id=order.sitio_id,
            recurso_id=order.orden_id,
            recurso_nombre=f"Despliegue rev. {order.revision_sitio}",
            metadatos={"revision_sitio": order.revision_sitio, "estado": "FALLIDO", "error": order.ultimo_error},
            estado_resultado="ERROR",
        )
    check_and_deploy_latest_pending_construction(database, sitio_id=order.sitio_id)
    database.commit()
    return OrdenDespliegueResponse.model_validate(order)
