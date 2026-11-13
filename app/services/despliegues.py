import hashlib
import re
from uuid import UUID, uuid4

import rfc8785
from sqlalchemy.orm import Session

from app.models import EntregaPendiente, OrdenDespliegue, Sitio, SolicitudConstruccion
from app.repository import despliegues as deployment_repository
from app.services.errors import (
    ConflictError,
    DeploymentInProgressError,
    DeploymentResultConflictError,
    InvalidStateError,
    NotFoundError,
    StaleRevisionError,
)


def deployment_request_fingerprint(*, solicitud_id: UUID, revision_sitio: int) -> str:
    payload = {"solicitud_id": str(solicitud_id), "revision_sitio": revision_sitio}
    return hashlib.sha256(rfc8785.dumps(payload)).hexdigest()


def _existing_order(
    session: Session, *, sitio_id: UUID, clave_idempotencia: UUID
) -> OrdenDespliegue | None:
    return deployment_repository.find_by_idempotency_key(
        session, sitio_id=sitio_id, clave_idempotencia=clave_idempotencia
    )


def _return_existing_or_conflict(
    existing: OrdenDespliegue | None, *, fingerprint: str
) -> OrdenDespliegue | None:
    if existing is None:
        return None
    if existing.huella_peticion != fingerprint:
        raise ConflictError("La clave de idempotencia ya fue utilizada con otra solicitud.")
    return existing


def request_deployment(
    session: Session,
    *,
    sitio_id: UUID,
    solicitud_id: UUID,
    revision_sitio: int,
    autorizada_por: UUID,
    clave_idempotencia: UUID,
) -> tuple[OrdenDespliegue, bool]:
    fingerprint = deployment_request_fingerprint(
        solicitud_id=solicitud_id, revision_sitio=revision_sitio
    )
    existing = _return_existing_or_conflict(
        _existing_order(session, sitio_id=sitio_id, clave_idempotencia=clave_idempotencia),
        fingerprint=fingerprint,
    )
    if existing is not None:
        return existing, False

    site = deployment_repository.lock_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")

    existing = _return_existing_or_conflict(
        _existing_order(session, sitio_id=sitio_id, clave_idempotencia=clave_idempotencia),
        fingerprint=fingerprint,
    )
    if existing is not None:
        return existing, False
    if revision_sitio != site.revision_actual:
        raise StaleRevisionError("La revision publica solicitada ya no es la vigente.")
    if site.despliegue_bloqueado_por is not None:
        raise DeploymentInProgressError("DESPLIEGUE_EN_CURSO")
    if deployment_repository.has_active_order(session, sitio_id):
        raise DeploymentInProgressError("DESPLIEGUE_EN_CURSO")

    construction = deployment_repository.get_construction(session, solicitud_id)
    if construction is None:
        raise NotFoundError("La solicitud de construccion no existe.")
    if construction.sitio_id != sitio_id or construction.revision_sitio != revision_sitio:
        raise InvalidStateError("La solicitud de construccion no corresponde al sitio y revision indicados.")
    if (
        construction.estado != "GENERADA"
        or construction.artefacto_id is None
        or not construction.artefacto_id.strip()
        or construction.checksum_artefacto is None
        or not re.fullmatch(r"[0-9a-f]{64}", construction.checksum_artefacto)
    ):
        raise InvalidStateError("La construccion no tiene un artefacto disponible para desplegar.")

    order = OrdenDespliegue(
        orden_id=uuid4(),
        solicitud_id=construction.solicitud_id,
        sitio_id=sitio_id,
        revision_sitio=revision_sitio,
        autorizada_por=autorizada_por,
        clave_idempotencia=clave_idempotencia,
        huella_peticion=fingerprint,
        estado="PENDIENTE",
    )
    delivery = EntregaPendiente(tipo="DESPLEGAR", referencia_id=order.orden_id, estado_entrega="PENDIENTE")
    site.despliegue_bloqueado_por = order.orden_id
    deployment_repository.save_order(session, order, delivery)
    return order, True


def get_deployment_authorization(
    session: Session, *, orden_id: UUID
) -> tuple[OrdenDespliegue, str | None, bool]:
    order = deployment_repository.get_order(session, orden_id)
    if order is None:
        raise NotFoundError("La orden de despliegue no existe.")
    construction = deployment_repository.get_construction(session, order.solicitud_id)
    site = deployment_repository.get_site(session, order.sitio_id)
    artifact_id = construction.artefacto_id if construction is not None else None
    authorized = (
        construction is not None
        and site is not None
        and order.estado in {"PENDIENTE", "EN_PROCESO"}
        and construction.sitio_id == order.sitio_id
        and construction.revision_sitio == order.revision_sitio
        and construction.estado == "GENERADA"
        and artifact_id is not None
        and bool(artifact_id.strip())
        and construction.checksum_artefacto is not None
        and bool(re.fullmatch(r"[0-9a-f]{64}", construction.checksum_artefacto))
        and site.revision_actual == order.revision_sitio
        and site.despliegue_bloqueado_por == order.orden_id
    )
    return order, artifact_id, authorized


def register_deployment_result(
    session: Session,
    *,
    orden_id: UUID,
    estado: str,
    despliegue_externo_id: str | None,
    ultimo_error: str | None,
    solicitud_id: UUID | None = None,
    sitio_id: UUID | None = None,
    revision_sitio: int | None = None,
    artefacto_id: str | None = None,
    destino_activado: str | None = None,
) -> tuple[OrdenDespliegue, bool]:
    order = deployment_repository.lock_order(session, orden_id)
    if order is None:
        raise NotFoundError("La orden de despliegue no existe.")
    construction = deployment_repository.get_construction(session, order.solicitud_id)
    validate_deployment_result_correlation(
        order,
        construction=construction,
        solicitud_id=solicitud_id,
        sitio_id=sitio_id,
        revision_sitio=revision_sitio,
        artefacto_id=artefacto_id,
    )
    incoming = (estado, despliegue_externo_id, ultimo_error)
    stored = (order.estado, order.despliegue_externo_id, order.ultimo_error)
    if order.estado in {"DESPLEGADA", "FALLIDA"}:
        if stored == incoming:
            return order, False
        raise DeploymentResultConflictError("El resultado de despliegue es incompatible con el estado actual.")
    if order.estado != "EN_PROCESO":
        raise DeploymentResultConflictError("El resultado de despliegue es incompatible con el estado actual.")

    site = deployment_repository.lock_order_site(session, order.sitio_id)
    if estado == "DESPLEGADA":
        validate_deployment_destination(site, destino_activado=destino_activado)
    order.estado = estado
    order.despliegue_externo_id = despliegue_externo_id
    order.ultimo_error = ultimo_error
    if site is not None and site.despliegue_bloqueado_por == order.orden_id:
        site.despliegue_bloqueado_por = None
    session.flush()
    return order, True


def validate_deployment_result_correlation(
    order: OrdenDespliegue,
    *,
    construction: SolicitudConstruccion | None,
    solicitud_id: UUID | None,
    sitio_id: UUID | None,
    revision_sitio: int | None,
    artefacto_id: str | None,
) -> None:
    if (
        (solicitud_id is not None and solicitud_id != order.solicitud_id)
        or (sitio_id is not None and sitio_id != order.sitio_id)
        or (revision_sitio is not None and revision_sitio != order.revision_sitio)
        or construction is None
        or (artefacto_id is not None and artefacto_id != construction.artefacto_id)
    ):
        raise DeploymentResultConflictError("El resultado de despliegue no corresponde a la orden.")


def validate_deployment_destination(site: Sitio | None, *, destino_activado: str | None) -> None:
    if (
        destino_activado is not None
        and site is not None
        and site.url_publica is not None
        and destino_activado.rstrip("/") != site.url_publica.rstrip("/")
    ):
        raise DeploymentResultConflictError("El destino activado no corresponde al sitio.")
