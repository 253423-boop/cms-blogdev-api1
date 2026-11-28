from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Publicacion, Sitio
from app.repository import editorial as editorial_repository
from app.services.errors import NotFoundError


def resolve_publication_urls(session: Session, sitio_id: UUID, urls: list[str]) -> list[UUID | None]:
    """Resolve public publication URLs supporting root and prefixed paths."""

    site = editorial_repository.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    base = _site_base(site.url_publica)
    slugs = {slug for url in urls if (slug := _slug_for_url(url, base)) is not None}
    publications = editorial_repository.public_publications_by_slug(
        session, sitio_id=sitio_id, slugs=slugs
    )
    ids_by_slug = {publication.slug: publication.publicacion_id for publication in publications}
    return [ids_by_slug.get(_slug_for_url(url, base)) for url in urls]


def _site_base(value: str | None) -> tuple[str, str, tuple[str, ...]] | None:
    if not value:
        return None
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.netloc:
        return None
    prefix_parts = tuple(part for part in parsed.path.split("/") if part)
    return parsed.scheme.casefold(), parsed.netloc.casefold(), prefix_parts


# Backward-compatible alias
_origin = _site_base


def _slug_for_url(value: str, base: tuple[str, str, tuple[str, ...]] | tuple[str, str] | None) -> str | None:
    if base is None:
        return None
    scheme = base[0]
    netloc = base[1]
    prefix_parts = base[2] if len(base) > 2 else ()

    parsed = urlsplit(value)
    if (parsed.scheme.casefold(), parsed.netloc.casefold()) != (scheme, netloc):
        return None

    parts = tuple(part for part in parsed.path.split("/") if part)
    if len(parts) <= len(prefix_parts) or parts[: len(prefix_parts)] != prefix_parts:
        return None

    rel_parts = parts[len(prefix_parts) :]

    # Root publication path (e.g. /publicada o /publicada.html)
    if len(rel_parts) == 1:
        candidate = rel_parts[0]
        if candidate.endswith(".html"):
            candidate = candidate[:-5]
        return candidate or None

    # Common editorial subfolders (e.g. /blog/mi-post, /posts/mi-post.html)
    if len(rel_parts) == 2 and rel_parts[0] in {"blog", "posts", "articulos", "p"}:
        candidate = rel_parts[1]
        if candidate.endswith(".html"):
            candidate = candidate[:-5]
        return candidate or None

    return None
