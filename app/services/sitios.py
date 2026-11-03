from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Sitio
from app.repository import editorial as editorial_repository
from app.services.errors import NotFoundError


def list_sites(session: Session) -> list[Sitio]:
    return editorial_repository.list_sites(session)


def get_site(session: Session, sitio_id: UUID) -> Sitio:
    site = editorial_repository.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    return site
