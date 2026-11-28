import hashlib
from uuid import UUID, uuid4, uuid5

import rfc8785
from sqlalchemy.orm import Session

from app.models import EntregaPendiente, SolicitudConstruccion
from app.repository import construcciones as construction_repository
from app.services.actividad import registrar_actividad
from app.services.errors import ConstructionResultConflictError, ConflictError, InvalidStateError, NotFoundError


def construction_request_fingerprint(*, revision_sitio: int) -> str:
    payload = {"revision_sitio": revision_sitio}
    return hashlib.sha256(rfc8785.dumps(payload)).hexdigest()


def _existing_request(
    session: Session, *, sitio_id: UUID, clave_idempotencia: UUID
) -> SolicitudConstruccion | None:
    return construction_repository.find_by_idempotency_key(
        session, sitio_id=sitio_id, clave_idempotencia=clave_idempotencia
    )


def request_construction(
    session: Session,
    *,
    sitio_id: UUID,
    revision_sitio: int,
    solicitada_por: UUID,
    clave_idempotencia: UUID,
) -> tuple[SolicitudConstruccion, bool]:
    fingerprint = construction_request_fingerprint(revision_sitio=revision_sitio)

    existing = _existing_request(session, sitio_id=sitio_id, clave_idempotencia=clave_idempotencia)
    if existing is not None:
        if existing.huella_peticion != fingerprint:
            raise ConflictError("La clave de idempotencia ya fue utilizada con otra solicitud.")
        return existing, False

    site = construction_repository.lock_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")

    # A concurrent request can commit while this transaction waits for the site lock.
    existing = _existing_request(session, sitio_id=sitio_id, clave_idempotencia=clave_idempotencia)
    if existing is not None:
        if existing.huella_peticion != fingerprint:
            raise ConflictError("La clave de idempotencia ya fue utilizada con otra solicitud.")
        return existing, False

    if revision_sitio != site.revision_actual:
        raise InvalidStateError("Solo se puede construir la revision publica actual del sitio.")

    revision = construction_repository.get_revision(session, sitio_id=sitio_id, revision_sitio=revision_sitio)
    if revision is None:
        raise NotFoundError("La revision publica solicitada no existe.")

    request = SolicitudConstruccion(
        solicitud_id=uuid4(),
        sitio_id=sitio_id,
        revision_sitio=revision.revision_sitio,
        solicitada_por=solicitada_por,
        clave_idempotencia=clave_idempotencia,
        huella_peticion=fingerprint,
        estado="PENDIENTE",
    )
    delivery = EntregaPendiente(tipo="CONSTRUIR", referencia_id=request.solicitud_id, estado_entrega="PENDIENTE")
    construction_repository.save_request(session, request, delivery)
    return request, True


def register_construction_result(
    session: Session,
    *,
    solicitud_id: UUID,
    estado: str,
    artefacto_id: str | None,
    checksum_artefacto: str | None,
    ultimo_error: str | None,
    sitio_id: UUID | None = None,
    revision_sitio: int | None = None,
) -> tuple[SolicitudConstruccion, bool]:
    request = construction_repository.lock_request(session, solicitud_id)
    if request is None:
        raise NotFoundError("La solicitud de construccion no existe.")
    validate_construction_result_correlation(
        request, sitio_id=sitio_id, revision_sitio=revision_sitio
    )

    incoming = (estado, artefacto_id, checksum_artefacto, ultimo_error)
    stored = (request.estado, request.artefacto_id, request.checksum_artefacto, request.ultimo_error)
    if request.estado in {"GENERADA", "FALLIDA"}:
        if stored == incoming:
            return request, False
        raise ConstructionResultConflictError("El resultado de construccion es incompatible con el estado actual.")
    if request.estado != "EN_PROCESO":
        raise ConstructionResultConflictError("El resultado de construccion es incompatible con el estado actual.")

    request.estado = estado
    request.artefacto_id = artefacto_id
    request.checksum_artefacto = checksum_artefacto
    request.ultimo_error = ultimo_error
    session.flush()
    return request, True


def validate_construction_result_correlation(
    request: SolicitudConstruccion,
    *,
    sitio_id: UUID | None,
    revision_sitio: int | None,
) -> None:
    if sitio_id is not None and sitio_id != request.sitio_id:
        raise ConstructionResultConflictError("El resultado de construccion no corresponde a la solicitud.")
    if revision_sitio is not None and revision_sitio != request.revision_sitio:
        raise ConstructionResultConflictError("El resultado de construccion no corresponde a la solicitud.")


def schedule_automatic_construction(
    session: Session,
    *,
    sitio_id: UUID,
    revision_sitio: int,
    solicitada_por: UUID,
) -> tuple[SolicitudConstruccion, bool]:
    """Schedule an automatic Astro SSG construction for a public revision using a deterministic idempotency key."""
    clave_idempotencia = uuid5(sitio_id, f"auto-build-rev-{revision_sitio}")
    construction, created = request_construction(
        session,
        sitio_id=sitio_id,
        revision_sitio=revision_sitio,
        solicitada_por=solicitada_por,
        clave_idempotencia=clave_idempotencia,
    )
    if created:
        registrar_actividad(
            session,
            tipo_accion="CONSTRUCCION_SOLICITADA",
            modulo="DESPLIEGUE",
            usuario_id=solicitada_por,
            usuario_email=None,
            sitio_id=sitio_id,
            recurso_id=construction.solicitud_id,
            recurso_nombre=f"Compilación rev. {construction.revision_sitio}",
            metadatos={
                "revision_sitio": construction.revision_sitio,
                "estado": construction.estado,
                "automatico": True,
            },
        )
    return construction, created

