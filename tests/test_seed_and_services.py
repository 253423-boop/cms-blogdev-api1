from datetime import datetime, timezone
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_engine
from app.models import Categoria, Plantilla, Publicacion, Sitio, Usuario
from app.seed import STANDARD_TEMPLATE_STRUCTURE, seed_initial_data
from app.services.categorias import create_category, delete_category, update_category
from app.services.errors import (
    ConflictError,
    PublicChangeNotAllowedError,
    ValidationError,
)
from app.services.publicaciones import create_draft, update_draft


@pytest.fixture
def database_session() -> Session:
    engine = get_engine()
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)

    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


def ensure_standard_template(session: Session) -> Plantilla:
    template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
    if template is None:
        template = Plantilla(nombre="Estándar", estructura=STANDARD_TEMPLATE_STRUCTURE)
        session.add(template)
        session.flush()
    return template


def create_site(session: Session, *, editorial_habilitado: bool = True) -> Sitio:
    site = Sitio(
        slug=f"site-{uuid4()}",
        nombre="Sitio de pruebas",
        editorial_habilitado=editorial_habilitado,
    )
    session.add(site)
    session.flush()
    return site


def test_seed_is_idempotent_and_hashes_only_new_passwords(database_session: Session) -> None:
    email = f" Admin-{uuid4()}@Example.Test "
    password = "Strong-test-password-42"

    first = seed_initial_data(database_session, admin_email=email, admin_password=password)
    user = database_session.scalar(select(Usuario).where(Usuario.email == email.strip().casefold()))
    assert first.usuario_creado is True
    assert user is not None
    assert user.password_hash != password
    assert user.password_hash.startswith("$argon2id$")
    PasswordHasher().verify(user.password_hash, password)

    sites = {
        site.slug: site
        for site in database_session.scalars(
            select(Sitio).where(Sitio.slug.in_(["blogdev", "landing-profesional"]))
        )
    }
    assert sites["blogdev"].nombre == "BlogDev"
    assert sites["blogdev"].editorial_habilitado is True
    assert sites["blogdev"].url_publica is None
    assert sites["landing-profesional"].nombre == "Landing Profesional"
    assert sites["landing-profesional"].editorial_habilitado is False
    assert sites["landing-profesional"].url_publica is None
    assert database_session.scalar(
        select(Plantilla).where(Plantilla.nombre == "Estándar")
    ).estructura == STANDARD_TEMPLATE_STRUCTURE

    password_hash = user.password_hash
    second = seed_initial_data(database_session, admin_email=email, admin_password="Different-password")
    database_session.refresh(user)
    assert second.usuario_creado is False
    assert second.sitios_creados == 0
    assert second.plantilla_creada is False
    assert user.password_hash == password_hash


def test_category_create_update_and_noop_revision(database_session: Session) -> None:
    site = create_site(database_session)
    category = create_category(
        database_session,
        sitio_id=site.sitio_id,
        nombre="  Noticias  ",
        slug="noticias",
    )
    assert category.nombre == "Noticias"
    assert category.nombre_normalizado == "noticias"
    assert category.revision_categoria == 1

    unchanged = update_category(
        database_session,
        categoria_id=category.categoria_id,
        revision_esperada=1,
    )
    assert unchanged.revision_categoria == 1

    updated = update_category(
        database_session,
        categoria_id=category.categoria_id,
        revision_esperada=1,
        nombre="Actualidad",
        slug="actualidad",
        descripcion="Contenido editorial en borrador.",
    )
    assert updated.revision_categoria == 2
    assert updated.nombre_normalizado == "actualidad"


def test_category_validation_and_duplicates_are_rejected(database_session: Session) -> None:
    site = create_site(database_session)
    create_category(database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias")

    with pytest.raises(ConflictError):
        create_category(database_session, sitio_id=site.sitio_id, nombre=" noticias ", slug="otra")
    with pytest.raises(ConflictError):
        create_category(database_session, sitio_id=site.sitio_id, nombre="Otra", slug="noticias")
    with pytest.raises(ValidationError):
        create_category(database_session, sitio_id=site.sitio_id, nombre=" ", slug="invalido")
    with pytest.raises(ValidationError):
        create_category(database_session, sitio_id=site.sitio_id, nombre="Valida", slug="Slug-Invalido")


def test_category_delete_is_blocked_when_referenced(database_session: Session) -> None:
    site = create_site(database_session)
    template = ensure_standard_template(database_session)
    category = create_category(database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias")
    draft = Publicacion(
        sitio_id=site.sitio_id,
        categoria_id=category.categoria_id,
        plantilla_id=template.plantilla_id,
        estado="BORRADOR",
    )
    database_session.add(draft)
    database_session.flush()

    with pytest.raises(ConflictError):
        delete_category(
            database_session,
            categoria_id=category.categoria_id,
            revision_esperada=category.revision_categoria,
        )


def test_category_with_public_content_cannot_change_in_41(database_session: Session) -> None:
    site = create_site(database_session)
    template = ensure_standard_template(database_session)
    category = create_category(database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias")
    database_session.add(
        Publicacion(
            sitio_id=site.sitio_id,
            categoria_id=category.categoria_id,
            plantilla_id=template.plantilla_id,
            estado="PUBLICADA",
        )
    )
    database_session.flush()

    with pytest.raises(PublicChangeNotAllowedError):
        update_category(
            database_session,
            categoria_id=category.categoria_id,
            revision_esperada=category.revision_categoria,
            nombre="Actualidad",
        )


def test_draft_creation_and_update_increment_revision(database_session: Session) -> None:
    ensure_standard_template(database_session)
    site = create_site(database_session)
    category = create_category(database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias")

    draft = create_draft(
        database_session,
        sitio_id=site.sitio_id,
        titulo="Borrador inicial",
        slug="borrador-inicial",
        contenido="<p>Contenido sin publicar</p>",
        categoria_id=category.categoria_id,
    )
    assert draft.estado == "BORRADOR"
    assert draft.revision_publicacion == 1
    assert draft.plantilla.nombre == "Estándar"

    unchanged = update_draft(
        database_session,
        publicacion_id=draft.publicacion_id,
        revision_esperada=1,
    )
    assert unchanged.revision_publicacion == 1

    updated = update_draft(
        database_session,
        publicacion_id=draft.publicacion_id,
        revision_esperada=1,
        contenido="<p>Contenido actualizado</p>",
    )
    assert updated.revision_publicacion == 2


def test_draft_rejects_duplicate_slug_and_foreign_category(database_session: Session) -> None:
    ensure_standard_template(database_session)
    first_site = create_site(database_session)
    second_site = create_site(database_session)
    foreign_category = create_category(
        database_session,
        sitio_id=second_site.sitio_id,
        nombre="Otra",
        slug="otra",
    )
    create_draft(database_session, sitio_id=first_site.sitio_id, slug="unico")

    with pytest.raises(ConflictError):
        create_draft(database_session, sitio_id=first_site.sitio_id, slug="unico")
    with pytest.raises(ValidationError):
        create_draft(
            database_session,
            sitio_id=first_site.sitio_id,
            categoria_id=foreign_category.categoria_id,
        )


def test_publication_changes_are_rejected_before_snapshot_delivery(database_session: Session) -> None:
    ensure_standard_template(database_session)
    site = create_site(database_session)
    publication = create_draft(database_session, sitio_id=site.sitio_id)
    publication.estado = "PUBLICADA"
    database_session.flush()

    with pytest.raises(PublicChangeNotAllowedError):
        update_draft(
            database_session,
            publicacion_id=publication.publicacion_id,
            revision_esperada=publication.revision_publicacion,
            titulo="No autorizado en 4.1",
        )
