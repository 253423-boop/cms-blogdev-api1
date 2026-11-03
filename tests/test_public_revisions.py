import hashlib
from uuid import uuid4

import pytest
import rfc8785
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_engine
from app.core.errors import ImmutableRecordError
from app.models import (
    Categoria,
    EntregaPendiente,
    OrdenDespliegue,
    Plantilla,
    Publicacion,
    RevisionSitio,
    Sitio,
    SolicitudConstruccion,
)
from app.seed import STANDARD_TEMPLATE_STRUCTURE
from app.services.categorias import create_category, update_public_category
from app.services.errors import (
    ConflictError,
    DeploymentInProgressError,
    EditorialDisabledError,
    ValidationError,
)
from app.services.publicaciones import (
    archive_published,
    create_draft,
    publish_draft,
    update_published,
)
from app.services.revisiones import canonicalize_snapshot, sanitize_public_html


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
        nombre="Sitio de revisiones",
        editorial_habilitado=editorial_habilitado,
    )
    session.add(site)
    session.flush()
    return site


def create_publishable_draft(session: Session, site: Sitio, category: Categoria) -> Publicacion:
    ensure_standard_template(session)
    return create_draft(
        session,
        sitio_id=site.sitio_id,
        titulo="Titulo publicado",
        slug=f"articulo-{uuid4()}",
        contenido='<p>Texto <strong>publico</strong> <a href="https://example.test">enlace</a></p>',
        categoria_id=category.categoria_id,
    )


def test_rfc8785_official_number_serialization_vector() -> None:
    value = {
        "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 1e-27],
        "string": "€$\u000f\nA'B\"\\\"/",
    }
    expected = (
        b'{"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
        b'"string":"\xe2\x82\xac$\\u000f\\nA\'B\\"\\\\\\"/"}'
    )

    assert rfc8785.dumps(value) == expected


def test_publication_creates_ordered_snapshot_and_checksum(database_session: Session) -> None:
    site = create_site(database_session)
    first_category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias"
    )
    second_category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Actualidad", slug="actualidad"
    )
    later_draft = create_publishable_draft(database_session, site, first_category)
    later_draft.slug = "zeta"
    earlier_draft = create_publishable_draft(database_session, site, second_category)
    earlier_draft.slug = "alfa"
    database_session.flush()

    publish_draft(
        database_session,
        publicacion_id=later_draft.publicacion_id,
        revision_esperada=later_draft.revision_publicacion,
    )
    _, revision_number = publish_draft(
        database_session,
        publicacion_id=earlier_draft.publicacion_id,
        revision_esperada=earlier_draft.revision_publicacion,
    )
    revision = database_session.get(RevisionSitio, (site.sitio_id, revision_number))

    assert revision_number == 2
    assert site.revision_actual == 2
    assert revision is not None
    assert [article["slug"] for article in revision.snapshot_publico["publicaciones"]] == [
        "alfa",
        "zeta",
    ]
    assert revision.snapshot_publico["sitio"] == {"nombre": site.nombre, "slug": site.slug}
    assert revision.snapshot_publico["plantilla"]["estructura"] == STANDARD_TEMPLATE_STRUCTURE
    assert revision.checksum_snapshot == hashlib.sha256(
        canonicalize_snapshot(revision.snapshot_publico)
    ).hexdigest()


def test_sanitization_and_meaningful_content_validation() -> None:
    sanitized = sanitize_public_html(
        '<script>alert(1)</script><p>Seguro <a href="javascript:alert(1)" target="_blank">enlace</a></p>'
    )

    assert "<script" not in sanitized
    assert "javascript:" not in sanitized
    assert "target=" not in sanitized
    assert "<a>enlace</a>" in sanitized
    with pytest.raises(ValidationError):
        sanitize_public_html("<p><br></p>")


def test_invalid_publish_rolls_back_article_and_site_revision(database_session: Session) -> None:
    site = create_site(database_session)
    category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias"
    )
    ensure_standard_template(database_session)
    draft = create_draft(
        database_session,
        sitio_id=site.sitio_id,
        titulo="Titulo valido",
        slug="contenido-vacio",
        contenido="<p><br></p>",
        categoria_id=category.categoria_id,
    )

    with pytest.raises(ValidationError):
        publish_draft(
            database_session,
            publicacion_id=draft.publicacion_id,
            revision_esperada=draft.revision_publicacion,
        )
    database_session.refresh(draft)
    database_session.refresh(site)
    assert draft.estado == "BORRADOR"
    assert site.revision_actual == 0
    assert database_session.scalar(
        select(func.count()).select_from(RevisionSitio).where(RevisionSitio.sitio_id == site.sitio_id)
    ) == 0


def test_update_archive_and_category_change_create_revisions(database_session: Session) -> None:
    site = create_site(database_session)
    category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias"
    )
    draft = create_publishable_draft(database_session, site, category)
    publication, revision_number = publish_draft(
        database_session,
        publicacion_id=draft.publicacion_id,
        revision_esperada=1,
    )
    unchanged, unchanged_revision = update_published(
        database_session,
        publicacion_id=publication.publicacion_id,
        revision_esperada=publication.revision_publicacion,
    )
    assert unchanged is publication
    assert unchanged_revision == 1
    with pytest.raises(ValidationError):
        update_published(
            database_session,
            publicacion_id=publication.publicacion_id,
            revision_esperada=publication.revision_publicacion,
            slug="slug-prohibido",
        )
    publication, revision_number = update_published(
        database_session,
        publicacion_id=publication.publicacion_id,
        revision_esperada=publication.revision_publicacion,
        contenido="<p>Contenido actualizado</p>",
    )
    category, revision_number = update_public_category(
        database_session,
        categoria_id=category.categoria_id,
        revision_esperada=category.revision_categoria,
        descripcion="Categoria visible",
    )
    publication, revision_number = archive_published(
        database_session,
        publicacion_id=publication.publicacion_id,
        revision_esperada=publication.revision_publicacion,
    )
    revision = database_session.get(RevisionSitio, (site.sitio_id, revision_number))

    assert publication.estado == "ARCHIVADA"
    assert site.revision_actual == 4
    assert revision is not None
    assert revision.snapshot_publico["publicaciones"] == []
    with pytest.raises(ConflictError):
        create_draft(database_session, sitio_id=site.sitio_id, slug=publication.slug)


def test_public_revision_is_immutable_through_orm(database_session: Session) -> None:
    site = create_site(database_session)
    category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias"
    )
    draft = create_publishable_draft(database_session, site, category)
    _, revision_number = publish_draft(
        database_session,
        publicacion_id=draft.publicacion_id,
        revision_esperada=draft.revision_publicacion,
    )
    revision = database_session.get(RevisionSitio, (site.sitio_id, revision_number))
    assert revision is not None

    with pytest.raises(ImmutableRecordError):
        with database_session.begin_nested():
            revision.motivo = "modificacion prohibida"
            database_session.flush()

    database_session.refresh(revision)
    assert revision.motivo == "publicacion_publicada"
    with pytest.raises(ImmutableRecordError):
        with database_session.begin_nested():
            database_session.delete(revision)
            database_session.flush()


def test_deployment_block_and_editorial_flag_prevent_editorial_changes(database_session: Session) -> None:
    disabled_site = create_site(database_session, editorial_habilitado=False)
    ensure_standard_template(database_session)
    with pytest.raises(EditorialDisabledError):
        create_draft(database_session, sitio_id=disabled_site.sitio_id)

    site = create_site(database_session)
    category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias"
    )
    draft = create_publishable_draft(database_session, site, category)
    site.despliegue_bloqueado_por = uuid4()
    database_session.flush()
    with pytest.raises(DeploymentInProgressError):
        publish_draft(
            database_session,
            publicacion_id=draft.publicacion_id,
            revision_esperada=draft.revision_publicacion,
        )
    assert site.revision_actual == 0


def test_public_changes_do_not_create_build_or_deployment_records(database_session: Session) -> None:
    site = create_site(database_session)
    category = create_category(
        database_session, sitio_id=site.sitio_id, nombre="Noticias", slug="noticias"
    )
    draft = create_publishable_draft(database_session, site, category)
    counts_before = (
        database_session.scalar(select(func.count()).select_from(SolicitudConstruccion)),
        database_session.scalar(select(func.count()).select_from(OrdenDespliegue)),
        database_session.scalar(select(func.count()).select_from(EntregaPendiente)),
    )

    publish_draft(
        database_session,
        publicacion_id=draft.publicacion_id,
        revision_esperada=draft.revision_publicacion,
    )
    counts_after = (
        database_session.scalar(select(func.count()).select_from(SolicitudConstruccion)),
        database_session.scalar(select(func.count()).select_from(OrdenDespliegue)),
        database_session.scalar(select(func.count()).select_from(EntregaPendiente)),
    )

    assert counts_after == counts_before
