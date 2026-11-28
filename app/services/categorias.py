import re
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Categoria, Sitio
from app.repository import editorial
from app.services.errors import (
    ConflictError,
    DuplicateResourceError,
    EditorialDisabledError,
    InvalidStateError,
    NotFoundError,
    PublicChangeNotAllowedError,
    ReferencedResourceError,
    StaleRevisionError,
    ValidationError,
)
from app.services.revisiones import create_public_revision, lock_site_for_public_change, require_editorial_enabled


SLUG_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
UNSET = object()


def _validate_name(nombre: str) -> tuple[str, str]:
    cleaned_name = nombre.strip()
    if not 1 <= len(cleaned_name) <= 100:
        raise ValidationError("El nombre de categoria debe tener entre 1 y 100 caracteres.")
    return cleaned_name, cleaned_name.casefold()


def _validate_slug(slug: str) -> str:
    cleaned_slug = slug.strip()
    if not SLUG_PATTERN.fullmatch(cleaned_slug):
        raise ValidationError("El slug de categoria no tiene un formato valido.")
    return cleaned_slug


def _get_site(session: Session, sitio_id: UUID) -> Sitio:
    site = editorial.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    return site


def get_category(session: Session, categoria_id: UUID) -> Categoria:
    category = editorial.get_category(session, categoria_id)
    if category is None:
        raise NotFoundError("La categoria no existe.")
    return category


def list_categories(session: Session, sitio_id: UUID) -> list[Categoria]:
    _get_site(session, sitio_id)
    return editorial.list_categories(session, sitio_id)


def _ensure_unique_values(
    session: Session,
    sitio_id: UUID,
    nombre_normalizado: str,
    slug: str,
    excluded_category_id: UUID | None = None,
) -> None:
    duplicate = editorial.category_conflict(
        session,
        sitio_id=sitio_id,
        nombre_normalizado=nombre_normalizado,
        slug=slug,
        excluded_id=excluded_category_id,
    )
    if duplicate is None:
        return
    if duplicate.nombre_normalizado == nombre_normalizado:
        raise DuplicateResourceError("Ya existe una categoria con ese nombre en el sitio.")
    raise DuplicateResourceError("Ya existe una categoria con ese slug en el sitio.")


def create_category(
    session: Session,
    *,
    sitio_id: UUID,
    nombre: str,
    slug: str,
    descripcion: str | None = None,
) -> Categoria:
    require_editorial_enabled(session, sitio_id)
    cleaned_name, normalized_name = _validate_name(nombre)
    cleaned_slug = _validate_slug(slug)
    _ensure_unique_values(session, sitio_id, normalized_name, cleaned_slug)

    category = Categoria(
        sitio_id=sitio_id,
        nombre=cleaned_name,
        nombre_normalizado=normalized_name,
        slug=cleaned_slug,
        descripcion=descripcion,
    )
    editorial.save(session, category)
    return category


def update_category(
    session: Session,
    *,
    categoria_id: UUID,
    revision_esperada: int,
    nombre: str | object = UNSET,
    slug: str | object = UNSET,
    descripcion: str | None | object = UNSET,
) -> Categoria:
    category = get_category(session, categoria_id)
    if revision_esperada < 1:
        raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
    if category.revision_categoria != revision_esperada:
        raise StaleRevisionError("La categoria fue modificada por otra operacion.")

    next_name = category.nombre
    next_normalized_name = category.nombre_normalizado
    next_slug = category.slug
    next_description = category.descripcion
    if nombre is not UNSET:
        next_name, next_normalized_name = _validate_name(nombre)
    if slug is not UNSET:
        next_slug = _validate_slug(slug)
    if descripcion is not UNSET:
        next_description = descripcion

    changed = (
        next_name != category.nombre
        or next_slug != category.slug
        or next_description != category.descripcion
    )
    if not changed:
        return category

    has_publication = editorial.category_has_publication(
        session, category.categoria_id, published_only=True
    )
    if has_publication:
        raise PublicChangeNotAllowedError(
            "Modificar una categoria publica requiere una RevisionSitio."
        )

    _ensure_unique_values(
        session,
        category.sitio_id,
        next_normalized_name,
        next_slug,
        category.categoria_id,
    )
    category.nombre = next_name
    category.nombre_normalizado = next_normalized_name
    category.slug = next_slug
    category.descripcion = next_description
    category.revision_categoria += 1
    editorial.flush(session)
    return category


def delete_category(session: Session, *, categoria_id: UUID, revision_esperada: int) -> None:
    category = get_category(session, categoria_id)
    require_editorial_enabled(session, category.sitio_id)
    if revision_esperada < 1:
        raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
    if category.revision_categoria != revision_esperada:
        raise StaleRevisionError("La categoria fue modificada por otra operacion.")
    is_referenced = editorial.category_has_publication(
        session, category.categoria_id, published_only=False
    )
    if is_referenced:
        raise ReferencedResourceError("No se puede eliminar una categoria referenciada por publicaciones.")
    editorial.delete(session, category)


def update_public_category(
    session: Session,
    *,
    categoria_id: UUID,
    revision_esperada: int,
    nombre: str | object = UNSET,
    slug: str | object = UNSET,
    descripcion: str | None | object = UNSET,
) -> tuple[Categoria, int]:
    """Update a category used publicly and atomically create a site revision."""
    category = get_category(session, categoria_id)
    with session.begin_nested():
        site = lock_site_for_public_change(session, category.sitio_id)
        locked_category = editorial.lock_category(session, categoria_id)
        if locked_category is None:
            raise NotFoundError("La categoria no existe.")
        if revision_esperada < 1:
            raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
        if locked_category.revision_categoria != revision_esperada:
            raise StaleRevisionError("La categoria fue modificada por otra operacion.")

        next_name = locked_category.nombre
        next_normalized_name = locked_category.nombre_normalizado
        next_slug = locked_category.slug
        next_description = locked_category.descripcion
        if nombre is not UNSET:
            next_name, next_normalized_name = _validate_name(nombre)
        if slug is not UNSET:
            next_slug = _validate_slug(slug)
        if descripcion is not UNSET:
            next_description = descripcion
        changed = (
            next_name != locked_category.nombre
            or next_slug != locked_category.slug
            or next_description != locked_category.descripcion
        )
        if not changed:
            return locked_category, site.revision_actual

        _ensure_unique_values(
            session,
            locked_category.sitio_id,
            next_normalized_name,
            next_slug,
            locked_category.categoria_id,
        )
        locked_category.nombre = next_name
        locked_category.nombre_normalizado = next_normalized_name
        locked_category.slug = next_slug
        locked_category.descripcion = next_description
        locked_category.revision_categoria += 1
        editorial.flush(session)
        revision = create_public_revision(session, site, motivo="categoria_actualizada")
    return locked_category, revision.revision_sitio


def update_editorial_category(
    session: Session,
    *,
    categoria_id: UUID,
    revision_esperada: int,
    nombre: str | object = UNSET,
    slug: str | object = UNSET,
    descripcion: str | None | object = UNSET,
) -> tuple[Categoria, int, bool]:
    """Update a category under its site lock and snapshot only public changes."""
    category = get_category(session, categoria_id)
    with session.begin_nested():
        site = editorial.lock_site(session, category.sitio_id)
        if site is None:
            raise NotFoundError("El sitio no existe.")
        if not site.editorial_habilitado:
            raise EditorialDisabledError("La edicion editorial esta deshabilitada para este sitio.")
        locked_category = editorial.lock_category(session, categoria_id)
        if locked_category is None:
            raise NotFoundError("La categoria no existe.")
        if revision_esperada < 1:
            raise ValidationError("revision_esperada debe ser mayor o igual a 1.")
        if locked_category.revision_categoria != revision_esperada:
            raise StaleRevisionError("La categoria fue modificada por otra operacion.")

        next_name = locked_category.nombre
        next_normalized_name = locked_category.nombre_normalizado
        next_slug = locked_category.slug
        next_description = locked_category.descripcion
        if nombre is not UNSET:
            next_name, next_normalized_name = _validate_name(nombre)
        if slug is not UNSET:
            next_slug = _validate_slug(slug)
        if descripcion is not UNSET:
            next_description = descripcion
        changed = (
            next_name != locked_category.nombre
            or next_slug != locked_category.slug
            or next_description != locked_category.descripcion
        )
        if not changed:
            return locked_category, site.revision_actual, False

        has_publication = editorial.category_has_publication(
            session, locked_category.categoria_id, published_only=True
        )
        if has_publication and site.despliegue_bloqueado_por is not None:
            from app.services.errors import DeploymentInProgressError

            raise DeploymentInProgressError("DESPLIEGUE_EN_CURSO")
        _ensure_unique_values(
            session,
            locked_category.sitio_id,
            next_normalized_name,
            next_slug,
            locked_category.categoria_id,
        )
        locked_category.nombre = next_name
        locked_category.nombre_normalizado = next_normalized_name
        locked_category.slug = next_slug
        locked_category.descripcion = next_description
        locked_category.revision_categoria += 1
        editorial.flush(session)
        if not has_publication:
            return locked_category, site.revision_actual, False
        revision = create_public_revision(session, site, motivo="categoria_actualizada")
    return locked_category, revision.revision_sitio, True
