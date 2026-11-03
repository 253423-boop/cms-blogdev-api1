from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Publicacion, Sitio
from app.repository import editorial as editorial_repository
from app.services.errors import NotFoundError


def resolve_publication_urls(session: Session, sitio_id: UUID, urls: list[str]) -> list[UUID | None]:
    """Resolve public one-segment publication URLs without exposing editorial data."""

    site = editorial_repository.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    origin = _origin(site.url_publica)
    slugs = {slug for url in urls if (slug := _slug_for_url(url, origin)) is not None}
    publications = editorial_repository.public_publications_by_slug(
        session, sitio_id=sitio_id, slugs=slugs
    )
    ids_by_slug = {publication.slug: publication.publicacion_id for publication in publications}
    return [ids_by_slug.get(_slug_for_url(url, origin)) for url in urls]


def _origin(value: str | None) -> tuple[str, str] | None:
    if not value:
        return None
    parsed = urlsplit(value)
    return parsed.scheme.casefold(), parsed.netloc.casefold()


def _slug_for_url(value: str, origin: tuple[str, str] | None) -> str | None:
    parsed = urlsplit(value)
    if origin is None or (parsed.scheme.casefold(), parsed.netloc.casefold()) != origin:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    return parts[0] if len(parts) == 1 else None
