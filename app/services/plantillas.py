from typing import Any

from sqlalchemy.orm import Session

from app.models import Plantilla, RevisionSitio, Sitio
from app.repository import editorial as editorial_repository
from app.services.errors import DeploymentInProgressError, NotFoundError, StaleRevisionError, ValidationError
from app.services.revisiones import create_public_revision


def get_standard_template(session: Session) -> Plantilla:
    template = editorial_repository.get_standard_template(session)
    if template is None:
        raise NotFoundError("La plantilla Estándar no ha sido inicializada.")
    return template


def update_standard_template(
    session: Session,
    *,
    revision_esperada: int,
    estructura: dict[str, Any],
) -> tuple[Plantilla, list[RevisionSitio]]:
    """Update the global template and atomically revise every affected site."""
    with session.begin_nested():
        template = editorial_repository.get_standard_template(session, lock=True)
        if template is None:
            raise NotFoundError("La plantilla Estándar no ha sido inicializada.")
        if revision_esperada < 1:
            raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
        if template.revision_plantilla != revision_esperada:
            raise StaleRevisionError("La plantilla fue modificada por otra operacion.")
        if template.estructura == estructura:
            return template, []

        sites = editorial_repository.lock_revision_sites(session)
        if any(site.despliegue_bloqueado_por is not None for site in sites):
            raise DeploymentInProgressError("DESPLIEGUE_EN_CURSO")

        template.estructura = estructura
        template.revision_plantilla += 1
        session.flush()
        revisions = [
            create_public_revision(session, site, motivo="plantilla_actualizada") for site in sites
        ]
    return template, revisions
