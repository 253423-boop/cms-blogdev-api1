import hashlib
from html.parser import HTMLParser
from uuid import UUID

import bleach
import rfc8785
from sqlalchemy.orm import Session

from app.models import Plantilla, Publicacion, RevisionSitio, Sitio
from app.repository import editorial as editorial_repository
from app.services.errors import DeploymentInProgressError, EditorialDisabledError, NotFoundError, ValidationError


ALLOWED_HTML_TAGS = [
    "p",
    "br",
    "h2",
    "h3",
    "h4",
    "strong",
    "em",
    "b",
    "i",
    "ul",
    "ol",
    "li",
    "a",
    "pre",
    "code",
    "blockquote",
]
ALLOWED_HTML_ATTRIBUTES = {"a": ["href", "title"]}
ALLOWED_HTML_PROTOCOLS = ["http", "https", "mailto"]


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def sanitize_html(content: str) -> str:
    """Sanitize editorial HTML with the shared public allowlist."""
    return bleach.clean(
        content,
        tags=ALLOWED_HTML_TAGS,
        attributes=ALLOWED_HTML_ATTRIBUTES,
        protocols=ALLOWED_HTML_PROTOCOLS,
        strip=True,
    )


def has_meaningful_html_text(content: str) -> bool:
    """Determine whether sanitized HTML contains visible textual content."""
    text_collector = _TextCollector()
    text_collector.feed(content)
    text_collector.close()
    return bool("".join(text_collector.parts).strip())


def sanitize_public_html(content: str | None) -> str:
    """Sanitize public HTML and require meaningful textual content."""
    if content is None:
        raise ValidationError("El contenido es obligatorio para publicar.")
    cleaned = sanitize_html(content)
    if not has_meaningful_html_text(cleaned):
        raise ValidationError("El contenido publico debe incluir texto significativo.")
    return cleaned


def lock_site_for_public_change(session: Session, sitio_id: UUID) -> Sitio:
    """Serialize public changes for a site and enforce editorial guards."""
    site = editorial_repository.lock_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    if not site.editorial_habilitado:
        raise EditorialDisabledError("La edicion editorial esta deshabilitada para este sitio.")
    if site.despliegue_bloqueado_por is not None:
        raise DeploymentInProgressError("DESPLIEGUE_EN_CURSO")
    return site


def require_editorial_enabled(session: Session, sitio_id: UUID) -> Sitio:
    """Check the editorial flag for operations without public impact."""
    site = editorial_repository.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    if not site.editorial_habilitado:
        raise EditorialDisabledError("La edicion editorial esta deshabilitada para este sitio.")
    return site


def build_public_snapshot(session: Session, site: Sitio) -> dict[str, object]:
    """Build the complete public representation for one locked site."""
    template = editorial_repository.get_standard_template(session)
    if template is None:
        raise NotFoundError("La plantilla Estándar no ha sido inicializada.")

    publications = editorial_repository.published_publications(session, site.sitio_id)
    public_articles: list[dict[str, object]] = []
    for publication in publications:
        if publication.categoria is None:
            raise ValidationError("Una publicacion publica requiere categoria.")
        public_articles.append(
            {
                "titulo": publication.titulo,
                "slug": publication.slug,
                "contenido": publication.contenido,
                "imagen_portada": publication.imagen_portada,
                "fecha_publicacion": (publication.creada_en or publication.actualizada_en).isoformat(),
                "categoria": {
                    "nombre": publication.categoria.nombre,
                    "slug": publication.categoria.slug,
                    "descripcion": publication.categoria.descripcion,
                },
            }
        )

    return {
        "sitio": {"nombre": site.nombre, "slug": site.slug},
        "plantilla": {"nombre": template.nombre, "estructura": template.estructura},
        "publicaciones": public_articles,
    }


def canonicalize_snapshot(snapshot: dict[str, object]) -> bytes:
    """Serialize a snapshot with RFC 8785 JSON Canonicalization Scheme."""
    return rfc8785.dumps(snapshot)


def create_public_revision(session: Session, site: Sitio, *, motivo: str) -> RevisionSitio:
    """Insert the next immutable revision after a public change under a site lock."""
    site.revision_actual += 1
    snapshot = build_public_snapshot(session, site)
    canonical_snapshot = canonicalize_snapshot(snapshot)
    revision = RevisionSitio(
        sitio_id=site.sitio_id,
        revision_sitio=site.revision_actual,
        snapshot_publico=snapshot,
        checksum_snapshot=hashlib.sha256(canonical_snapshot).hexdigest(),
        motivo=motivo,
    )
    editorial_repository.save(session, revision)
    return revision


def get_public_revision(session: Session, *, sitio_id: UUID, revision_sitio: int) -> RevisionSitio:
    site = editorial_repository.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    revision = editorial_repository.get_revision(session, sitio_id, revision_sitio)
    if revision is None:
        raise NotFoundError("La revision publica solicitada no existe.")
    return revision
