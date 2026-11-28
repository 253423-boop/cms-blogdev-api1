from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, joinedload

from app.models import Categoria, Plantilla, Publicacion, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario


def get_user_by_email(session: Session, email: str) -> Usuario | None:
    return session.scalar(select(Usuario).where(Usuario.email == email))


def lock_session_by_token(session: Session, token_hash: str) -> Sesion | None:
    return session.scalar(
        select(Sesion).options(joinedload(Sesion.usuario)).where(Sesion.token_hash == token_hash).with_for_update(of=Sesion)
    )


def get_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.get(Sitio, sitio_id)


def list_sites(session: Session, *, solo_activos: bool = True) -> list[Sitio]:
    query = select(Sitio)
    if solo_activos:
        query = query.where(Sitio.activo.is_(True))
    return list(session.scalars(query.order_by(Sitio.slug)))


def lock_site(session: Session, sitio_id: UUID) -> Sitio | None:
    return session.scalar(select(Sitio).where(Sitio.sitio_id == sitio_id).with_for_update())


def get_category(session: Session, categoria_id: UUID) -> Categoria | None:
    return session.get(Categoria, categoria_id)


def list_categories(session: Session, sitio_id: UUID) -> list[Categoria]:
    return list(session.scalars(select(Categoria).where(Categoria.sitio_id == sitio_id).order_by(Categoria.slug)))


def category_conflict(session: Session, *, sitio_id: UUID, nombre_normalizado: str, slug: str, excluded_id: UUID | None = None) -> Categoria | None:
    query = select(Categoria).where(Categoria.sitio_id == sitio_id, (Categoria.nombre_normalizado == nombre_normalizado) | (Categoria.slug == slug))
    if excluded_id is not None:
        query = query.where(Categoria.categoria_id != excluded_id)
    return session.scalar(query)


def category_has_publication(session: Session, categoria_id: UUID, *, published_only: bool) -> bool:
    predicate = Publicacion.categoria_id == categoria_id
    if published_only:
        predicate = predicate & (Publicacion.estado == "PUBLICADA")
    return bool(session.scalar(select(exists().where(predicate))))


def lock_category(session: Session, categoria_id: UUID) -> Categoria | None:
    return session.scalar(select(Categoria).where(Categoria.categoria_id == categoria_id).with_for_update())


def get_standard_template(session: Session, *, lock: bool = False) -> Plantilla | None:
    query = select(Plantilla).where(Plantilla.nombre == "Estándar")
    return session.scalar(query.with_for_update() if lock else query)


def get_publication(session: Session, publicacion_id: UUID) -> Publicacion | None:
    return session.get(Publicacion, publicacion_id)


def lock_publication(session: Session, publicacion_id: UUID) -> Publicacion | None:
    return session.scalar(select(Publicacion).where(Publicacion.publicacion_id == publicacion_id).with_for_update())


def get_category_for_site(session: Session, categoria_id: UUID) -> Categoria | None:
    return session.get(Categoria, categoria_id)


def publication_slug_conflict(session: Session, *, sitio_id: UUID, slug: str, excluded_id: UUID | None = None) -> bool:
    query = select(Publicacion).where(Publicacion.sitio_id == sitio_id, Publicacion.slug == slug)
    if excluded_id is not None:
        query = query.where(Publicacion.publicacion_id != excluded_id)
    return session.scalar(query) is not None


def list_publications(session: Session, *, sitio_id: UUID, estado: str | None, categoria_id: UUID | None) -> list[Publicacion]:
    query = select(Publicacion).where(Publicacion.sitio_id == sitio_id)
    if estado is not None:
        query = query.where(Publicacion.estado == estado)
    if categoria_id is not None:
        query = query.where(Publicacion.categoria_id == categoria_id)
    return list(session.scalars(query.order_by(Publicacion.slug.asc().nulls_last())))


def list_drafts(session: Session, sitio_id: UUID) -> list[Publicacion]:
    return list(session.scalars(select(Publicacion).where(Publicacion.sitio_id == sitio_id, Publicacion.estado == "BORRADOR").order_by(Publicacion.publicacion_id)))


def published_publications(session: Session, sitio_id: UUID) -> list[Publicacion]:
    return session.scalars(select(Publicacion).options(joinedload(Publicacion.categoria)).where(Publicacion.sitio_id == sitio_id, Publicacion.estado == "PUBLICADA").order_by(Publicacion.slug)).all()


def save(session: Session, entity: object) -> None:
    session.add(entity)
    session.flush()


def delete(session: Session, entity: object) -> None:
    session.delete(entity)
    session.flush()


def flush(session: Session) -> None:
    session.flush()


def save_session(session: Session, db_session: Sesion) -> None:
    save(session, db_session)


def lock_revision_sites(session: Session) -> list[Sitio]:
    return list(session.scalars(select(Sitio).where(Sitio.revision_actual > 0).order_by(Sitio.sitio_id).with_for_update()))


def get_revision(session: Session, sitio_id: UUID, revision_sitio: int) -> RevisionSitio | None:
    return session.get(RevisionSitio, (sitio_id, revision_sitio))


def get_construction(session: Session, solicitud_id: UUID) -> SolicitudConstruccion | None:
    return session.get(SolicitudConstruccion, solicitud_id)


def public_publications_by_slug(session: Session, *, sitio_id: UUID, slugs: set[str]) -> list[Publicacion]:
    return list(session.scalars(select(Publicacion).where(Publicacion.sitio_id == sitio_id, Publicacion.slug.in_(slugs), Publicacion.estado.in_(("PUBLICADA", "ARCHIVADA")))))
