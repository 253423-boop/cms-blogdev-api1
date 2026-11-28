from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import Base, get_engine
from app.models import (
    Actividad,
    Categoria,
    EntregaPendiente,
    OrdenDespliegue,
    Plantilla,
    Publicacion,
    RevisionSitio,
    Sitio,
    SolicitudConstruccion,
    Usuario,
)


EXPECTED_TABLES = {
    "actividades",
    "usuarios",
    "sesiones",
    "sitios",
    "publicaciones",
    "categorias",
    "plantillas",
    "revisiones_sitio",
    "solicitudes_construccion",
    "ordenes_despliegue",
    "entregas_pendientes",
}

SHA256 = "a" * 64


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


def create_required_graph(session: Session) -> dict[str, object]:
    user = Usuario(
        usuario_id=uuid4(),
        email=f"admin-{uuid4()}@example.test",
        password_hash="argon2id-hash-placeholder",
        activo=True,
    )
    site = Sitio(
        sitio_id=uuid4(),
        slug=f"site-{uuid4()}",
        nombre="Sitio de prueba",
        editorial_habilitado=True,
    )
    template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
    if template is None:
        template = Plantilla(
            plantilla_id=uuid4(),
            nombre="Estándar",
            estructura={"secciones": ["titulo", "contenido"]},
        )
    category = Categoria(
        categoria_id=uuid4(),
        sitio_id=site.sitio_id,
        nombre="General",
        nombre_normalizado="general",
        slug="general",
    )
    revision = RevisionSitio(
        sitio_id=site.sitio_id,
        revision_sitio=0,
        snapshot_publico={"sitio": site.slug, "publicaciones": []},
        checksum_snapshot=SHA256,
        motivo="Creacion inicial del sitio",
    )
    session.add_all([user, site, template, category, revision])
    session.flush()
    return {
        "user": user,
        "site": site,
        "template": template,
        "category": category,
        "revision": revision,
    }


def test_metadata_registers_the_cms_tables() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_database_schema_has_business_tables() -> None:
    inspector = inspect(get_engine())

    assert set(inspector.get_table_names(schema="public")) - {"alembic_version"} == EXPECTED_TABLES


def test_standard_template_constraints(database_session: Session) -> None:
    with pytest.raises(IntegrityError):
        with database_session.begin_nested():
            database_session.add(
                Plantilla(plantilla_id=uuid4(), nombre="Alterna", estructura={"tema": {}})
            )
            database_session.flush()

    existing_template = database_session.scalar(
        select(Plantilla).where(Plantilla.nombre == "Estándar")
    )
    if existing_template is None:
        database_session.add(
            Plantilla(plantilla_id=uuid4(), nombre="Estándar", estructura={"tema": {}})
        )
        database_session.flush()

    with pytest.raises(IntegrityError):
        with database_session.begin_nested():
            database_session.add(
                Plantilla(plantilla_id=uuid4(), nombre="Estándar", estructura={"tema": {}})
            )
            database_session.flush()


def test_publication_category_must_belong_to_its_site(database_session: Session) -> None:
    graph = create_required_graph(database_session)
    other_site = Sitio(
        sitio_id=uuid4(),
        slug=f"other-site-{uuid4()}",
        nombre="Otro sitio",
        editorial_habilitado=False,
    )
    other_category = Categoria(
        categoria_id=uuid4(),
        sitio_id=other_site.sitio_id,
        nombre="Otra",
        nombre_normalizado="otra",
        slug="otra",
    )
    database_session.add_all([other_site, other_category])
    database_session.flush()

    with pytest.raises(IntegrityError):
        with database_session.begin_nested():
            database_session.add(
                Publicacion(
                    publicacion_id=uuid4(),
                    sitio_id=graph["site"].sitio_id,
                    titulo="Borrador",
                    categoria_id=other_category.categoria_id,
                    plantilla_id=graph["template"].plantilla_id,
                )
            )
            database_session.flush()


def test_generated_build_requires_artifact_and_checksum(database_session: Session) -> None:
    graph = create_required_graph(database_session)

    with pytest.raises(IntegrityError):
        with database_session.begin_nested():
            database_session.add(
                SolicitudConstruccion(
                    solicitud_id=uuid4(),
                    sitio_id=graph["site"].sitio_id,
                    revision_sitio=0,
                    solicitada_por=graph["user"].usuario_id,
                    clave_idempotencia=uuid4(),
                    huella_peticion=SHA256,
                    estado="GENERADA",
                )
            )
            database_session.flush()


def test_active_deployment_index_allows_only_one_order_per_site(database_session: Session) -> None:
    graph = create_required_graph(database_session)
    request = SolicitudConstruccion(
        solicitud_id=uuid4(),
        sitio_id=graph["site"].sitio_id,
        revision_sitio=0,
        solicitada_por=graph["user"].usuario_id,
        clave_idempotencia=uuid4(),
        huella_peticion=SHA256,
        estado="GENERADA",
        artefacto_id="artifact-1",
        checksum_artefacto=SHA256,
    )
    database_session.add(request)
    database_session.flush()

    database_session.add(
        OrdenDespliegue(
            orden_id=uuid4(),
            solicitud_id=request.solicitud_id,
            sitio_id=request.sitio_id,
            revision_sitio=request.revision_sitio,
            autorizada_por=graph["user"].usuario_id,
            clave_idempotencia=uuid4(),
            huella_peticion=SHA256,
            estado="PENDIENTE",
        )
    )
    database_session.flush()

    with pytest.raises(IntegrityError):
        with database_session.begin_nested():
            database_session.add(
                OrdenDespliegue(
                    orden_id=uuid4(),
                    solicitud_id=request.solicitud_id,
                    sitio_id=request.sitio_id,
                    revision_sitio=request.revision_sitio,
                    autorizada_por=graph["user"].usuario_id,
                    clave_idempotencia=uuid4(),
                    huella_peticion=SHA256,
                    estado="EN_PROCESO",
                )
            )
            database_session.flush()


def test_outbox_lease_fields_must_be_set_together(database_session: Session) -> None:
    with pytest.raises(IntegrityError):
        with database_session.begin_nested():
            database_session.add(
                EntregaPendiente(
                    entrega_id=uuid4(),
                    tipo="CONSTRUIR",
                    referencia_id=uuid4(),
                    reclamada_hasta=datetime.now(timezone.utc),
                )
            )
            database_session.flush()
