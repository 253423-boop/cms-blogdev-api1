from html import escape
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Plantilla, Publicacion, Sitio
from app.repository import editorial
from app.services.categorias import SLUG_PATTERN, UNSET
from app.services.errors import (
    ConflictError,
    DuplicateResourceError,
    InvalidStateError,
    NotFoundError,
    PublicChangeNotAllowedError,
    StaleRevisionError,
    ValidationError,
)
from app.services.revisiones import (
    create_public_revision,
    has_meaningful_html_text,
    lock_site_for_public_change,
    require_editorial_enabled,
    sanitize_html,
    sanitize_public_html,
)


def _get_site(session: Session, sitio_id: UUID) -> Sitio:
    site = editorial.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    return site


def _get_standard_template(session: Session) -> Plantilla:
    template = editorial.get_standard_template(session)
    if template is None:
        raise NotFoundError("La plantilla Estándar no ha sido inicializada.")
    return template


def _validate_slug(slug: str | None) -> str | None:
    if slug is None:
        return None
    cleaned_slug = slug.strip()
    if not SLUG_PATTERN.fullmatch(cleaned_slug):
        raise ValidationError("El slug de publicacion no tiene un formato valido.")
    return cleaned_slug


def _validate_category(session: Session, sitio_id: UUID, categoria_id: UUID | None) -> None:
    if categoria_id is None:
        return
    category = editorial.get_category_for_site(session, categoria_id)
    if category is None or category.sitio_id != sitio_id:
        raise ValidationError("La categoria debe pertenecer al mismo sitio que la publicacion.")


def _ensure_unique_slug(
    session: Session,
    sitio_id: UUID,
    slug: str | None,
    excluded_publication_id: UUID | None = None,
) -> None:
    if slug is None:
        return
    if editorial.publication_slug_conflict(
        session,
        sitio_id=sitio_id,
        slug=slug,
        excluded_id=excluded_publication_id,
    ):
        raise DuplicateResourceError("Ya existe una publicacion con ese slug en el sitio.")


def create_draft(
    session: Session,
    *,
    sitio_id: UUID,
    titulo: str | None = None,
    slug: str | None = None,
    contenido: str | None = None,
    imagen_portada: str | None = None,
    categoria_id: UUID | None = None,
) -> Publicacion:
    require_editorial_enabled(session, sitio_id)
    cleaned_slug = _validate_slug(slug)
    _validate_category(session, sitio_id, categoria_id)
    _ensure_unique_slug(session, sitio_id, cleaned_slug)
    draft = Publicacion(
        sitio_id=sitio_id,
        titulo=titulo,
        slug=cleaned_slug,
        contenido=contenido,
        imagen_portada=imagen_portada,
        categoria_id=categoria_id,
        plantilla_id=_get_standard_template(session).plantilla_id,
    )
    editorial.save(session, draft)
    return draft


def get_draft(session: Session, publicacion_id: UUID) -> Publicacion:
    publication = editorial.get_publication(session, publicacion_id)
    if publication is None:
        raise NotFoundError("La publicacion no existe.")
    if publication.estado != "BORRADOR":
        raise PublicChangeNotAllowedError(
            "Las operaciones de contenido publico requieren RevisionSitio."
        )
    return publication


def get_publication(session: Session, publicacion_id: UUID) -> Publicacion:
    publication = editorial.get_publication(session, publicacion_id)
    if publication is None:
        raise NotFoundError("La publicacion no existe.")
    return publication


def render_publication_preview(session: Session, publicacion_id: UUID) -> str:
    """Render a private, side-effect-free preview for any editorial state."""
    publication = get_publication(session, publicacion_id)
    template = _get_standard_template(session)
    theme = template.estructura["tema"]
    title = publication.titulo.strip() if publication.titulo and publication.titulo.strip() else "Sin título"
    cleaned_content = sanitize_html(publication.contenido or "")
    if has_meaningful_html_text(cleaned_content):
        content = cleaned_content
    else:
        content = '<p class="placeholder">Sin contenido</p>'
    archived_notice = (
        '<p class="estado-archivada">Publicación archivada</p>'
        if publication.estado == "ARCHIVADA"
        else ""
    )
    portada_html = (
        f'<div class="portada-wrapper"><img src="{escape(publication.imagen_portada)}" alt="{escape(title)}" style="max-width: 100%; border-radius: 12px; margin-bottom: 1.5rem;" /></div>'
        if publication.imagen_portada
        else ""
    )
    color = escape(str(theme["color_principal"]))
    width = escape(str(theme["ancho_contenido_px"]))
    return f"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<title>{escape(title)}</title>
<style>
:root {{ color: {color}; }}
body {{ font-family: system-ui, sans-serif; margin: 0; background: #fff; color: #1f2937; }}
main {{ max-width: {width}px; margin: 0 auto; padding: 2rem 1rem; }}
h1 {{ color: {color}; }}
.estado-archivada {{ color: #7c2d12; font-size: .9rem; }}
.placeholder {{ color: #6b7280; font-style: italic; }}
</style>
</head>
<body>
<main>
{archived_notice}
{portada_html}
<h1>{escape(title)}</h1>
<article>{content}</article>
</main>
</body>
</html>"""


def list_publications(
    session: Session,
    *,
    sitio_id: UUID,
    estado: str | None = None,
    categoria_id: UUID | None = None,
) -> list[Publicacion]:
    _get_site(session, sitio_id)
    return editorial.list_publications(
        session, sitio_id=sitio_id, estado=estado, categoria_id=categoria_id
    )


def list_drafts(session: Session, sitio_id: UUID) -> list[Publicacion]:
    _get_site(session, sitio_id)
    return editorial.list_drafts(session, sitio_id)


def update_draft(
    session: Session,
    *,
    publicacion_id: UUID,
    revision_esperada: int,
    titulo: str | None | object = UNSET,
    slug: str | None | object = UNSET,
    contenido: str | None | object = UNSET,
    imagen_portada: str | None | object = UNSET,
    categoria_id: UUID | None | object = UNSET,
) -> Publicacion:
    draft = get_draft(session, publicacion_id)
    require_editorial_enabled(session, draft.sitio_id)
    if revision_esperada < 1:
        raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
    if draft.revision_publicacion != revision_esperada:
        raise StaleRevisionError("La publicacion fue modificada por otra operacion.")

    next_title = draft.titulo if titulo is UNSET else titulo
    next_slug = draft.slug if slug is UNSET else _validate_slug(slug)
    next_content = draft.contenido if contenido is UNSET else contenido
    next_cover = draft.imagen_portada if imagen_portada is UNSET else imagen_portada
    next_category_id = draft.categoria_id if categoria_id is UNSET else categoria_id
    _validate_category(session, draft.sitio_id, next_category_id)

    changed = (
        next_title != draft.titulo
        or next_slug != draft.slug
        or next_content != draft.contenido
        or next_cover != draft.imagen_portada
        or next_category_id != draft.categoria_id
    )
    if not changed:
        return draft

    _ensure_unique_slug(session, draft.sitio_id, next_slug, draft.publicacion_id)
    draft.titulo = next_title
    draft.slug = next_slug
    draft.contenido = next_content
    draft.imagen_portada = next_cover
    draft.categoria_id = next_category_id
    draft.revision_publicacion += 1
    editorial.flush(session)
    return draft


def _validate_publication_for_public(session: Session, publication: Publicacion) -> tuple[str, str, str]:
    if publication.titulo is None:
        raise ValidationError("El titulo es obligatorio para publicar.")
    title = publication.titulo.strip()
    if not 5 <= len(title) <= 150:
        raise ValidationError("El titulo publicado debe tener entre 5 y 150 caracteres.")
    slug = _validate_slug(publication.slug)
    if slug is None:
        raise ValidationError("El slug es obligatorio para publicar.")
    _ensure_unique_slug(session, publication.sitio_id, slug, publication.publicacion_id)
    if publication.categoria_id is None:
        raise ValidationError("La categoria es obligatoria para publicar.")
    _validate_category(session, publication.sitio_id, publication.categoria_id)
    template = _get_standard_template(session)
    if publication.plantilla_id != template.plantilla_id:
        raise ValidationError("La publicacion debe usar la plantilla Estándar.")
    return title, slug, sanitize_public_html(publication.contenido)


def publish_draft(
    session: Session, *, publicacion_id: UUID, revision_esperada: int
) -> tuple[Publicacion, int]:
    """Publish a valid draft and create its site's immutable public revision."""
    existing_publication = editorial.get_publication(session, publicacion_id)
    if existing_publication is None:
        raise NotFoundError("La publicacion no existe.")
    with session.begin_nested():
        site = lock_site_for_public_change(session, existing_publication.sitio_id)
        publication = editorial.lock_publication(session, publicacion_id)
        if revision_esperada < 1:
            raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
        if publication.revision_publicacion != revision_esperada:
            raise StaleRevisionError("La publicacion fue modificada por otra operacion.")
        if publication.estado != "BORRADOR":
            raise ValidationError("Solo un borrador puede publicarse.")
        title, slug, content = _validate_publication_for_public(session, publication)
        publication.titulo = title
        publication.slug = slug
        publication.contenido = content
        publication.estado = "PUBLICADA"
        publication.revision_publicacion += 1
        editorial.flush(session)
        revision = create_public_revision(session, site, motivo="publicacion_publicada")
    return publication, revision.revision_sitio


def update_published(
    session: Session,
    *,
    publicacion_id: UUID,
    revision_esperada: int,
    titulo: str | object = UNSET,
    slug: str | object = UNSET,
    contenido: str | object = UNSET,
    imagen_portada: str | None | object = UNSET,
    categoria_id: UUID | None | object = UNSET,
) -> tuple[Publicacion, int]:
    """Update public content while preserving a published slug and snapshot history."""
    existing_publication = editorial.get_publication(session, publicacion_id)
    if existing_publication is None:
        raise NotFoundError("La publicacion no existe.")
    with session.begin_nested():
        site = lock_site_for_public_change(session, existing_publication.sitio_id)
        publication = editorial.lock_publication(session, publicacion_id)
        if revision_esperada < 1:
            raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
        if publication.revision_publicacion != revision_esperada:
            raise StaleRevisionError("La publicacion fue modificada por otra operacion.")
        if publication.estado != "PUBLICADA":
            raise PublicChangeNotAllowedError("La publicacion no esta publicada.")
        if slug is not UNSET and _validate_slug(slug) != publication.slug:
            raise ValidationError("El slug de una publicacion publicada no se puede modificar.")

        next_title = publication.titulo if titulo is UNSET else titulo
        next_content = publication.contenido if contenido is UNSET else contenido
        next_cover = publication.imagen_portada if imagen_portada is UNSET else imagen_portada
        next_category_id = publication.categoria_id if categoria_id is UNSET else categoria_id
        changed = (
            next_title != publication.titulo
            or next_content != publication.contenido
            or next_cover != publication.imagen_portada
            or next_category_id != publication.categoria_id
        )
        if not changed:
            return publication, site.revision_actual

        publication.titulo = next_title
        publication.contenido = next_content
        publication.imagen_portada = next_cover
        publication.categoria_id = next_category_id
        title, _, content = _validate_publication_for_public(session, publication)
        publication.titulo = title
        publication.contenido = content
        publication.revision_publicacion += 1
        editorial.flush(session)
        revision = create_public_revision(session, site, motivo="publicacion_actualizada")
    return publication, revision.revision_sitio


def archive_published(
    session: Session, *, publicacion_id: UUID, revision_esperada: int
) -> tuple[Publicacion, int]:
    """Archive a public article and create a revision that excludes it."""
    existing_publication = editorial.get_publication(session, publicacion_id)
    if existing_publication is None:
        raise NotFoundError("La publicacion no existe.")
    with session.begin_nested():
        site = lock_site_for_public_change(session, existing_publication.sitio_id)
        publication = editorial.lock_publication(session, publicacion_id)
        if revision_esperada < 1:
            raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
        if publication.revision_publicacion != revision_esperada:
            raise StaleRevisionError("La publicacion fue modificada por otra operacion.")
        if publication.estado != "PUBLICADA":
            raise ValidationError("Solo una publicacion publicada puede archivarse.")
        publication.estado = "ARCHIVADA"
        publication.revision_publicacion += 1
        editorial.flush(session)
        revision = create_public_revision(session, site, motivo="publicacion_archivada")
    return publication, revision.revision_sitio


def update_publication(
    session: Session,
    *,
    publicacion_id: UUID,
    revision_esperada: int,
    titulo: str | None | object = UNSET,
    slug: str | None | object = UNSET,
    contenido: str | None | object = UNSET,
    imagen_portada: str | None | object = UNSET,
    categoria_id: UUID | None | object = UNSET,
) -> tuple[Publicacion, int]:
    """Apply the update semantics corresponding to the publication's state."""
    publication = get_publication(session, publicacion_id)
    if publication.estado == "BORRADOR":
        updated = update_draft(
            session,
            publicacion_id=publicacion_id,
            revision_esperada=revision_esperada,
            titulo=titulo,
            slug=slug,
            contenido=contenido,
            imagen_portada=imagen_portada,
            categoria_id=categoria_id,
        )
        return updated, _get_site(session, updated.sitio_id).revision_actual
    if publication.estado == "PUBLICADA":
        return update_published(
            session,
            publicacion_id=publicacion_id,
            revision_esperada=revision_esperada,
            titulo=titulo,
            slug=slug,
            contenido=contenido,
            imagen_portada=imagen_portada,
            categoria_id=categoria_id,
        )
    raise InvalidStateError("Una publicacion archivada no se puede modificar.")
