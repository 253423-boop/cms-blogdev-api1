import hashlib
import queue
import threading
import time
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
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
from app.services.categorias import create_category
from app.services.errors import StaleRevisionError
from app.services.plantillas import update_standard_template
from app.services.publicaciones import create_draft, publish_draft
from app.services.revisiones import canonicalize_snapshot


def get_test_engine():
    settings = get_settings()
    if settings.database_url is None or settings.test_database_url is None:
        pytest.skip("TEST_DATABASE_URL no esta configurada.")
    return create_engine(settings.test_database_url, pool_pre_ping=True)


def create_concurrency_fixture(session: Session) -> tuple[UUID, UUID, UUID, UUID]:
    template = Plantilla(
        plantilla_id=uuid4(), nombre="Estándar", estructura=STANDARD_TEMPLATE_STRUCTURE
    )
    site = Sitio(
        sitio_id=uuid4(),
        nombre="Sitio de concurrencia",
        slug=f"concurrencia-{uuid4()}",
        editorial_habilitado=True,
    )
    session.add_all([template, site])
    session.flush()
    category = create_category(
        session, sitio_id=site.sitio_id, nombre="Noticias", slug=f"noticias-{uuid4()}"
    )
    first = create_draft(
        session,
        sitio_id=site.sitio_id,
        titulo="Primer articulo publico",
        slug=f"primer-articulo-{uuid4()}",
        contenido="<p>Primer contenido</p>",
        categoria_id=category.categoria_id,
    )
    second = create_draft(
        session,
        sitio_id=site.sitio_id,
        titulo="Segundo articulo publico",
        slug=f"segundo-articulo-{uuid4()}",
        contenido="<p>Segundo contenido</p>",
        categoria_id=category.categoria_id,
    )
    return site.sitio_id, first.publicacion_id, second.publicacion_id, template.plantilla_id


def cleanup_fixture(engine, site_id: UUID, template_id: UUID) -> None:
    with engine.begin() as connection:
        publication_ids = select(Publicacion.publicacion_id).where(Publicacion.sitio_id == site_id)
        category_ids = select(Categoria.categoria_id).where(Categoria.sitio_id == site_id)
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id == site_id))
        connection.execute(delete(Publicacion).where(Publicacion.publicacion_id.in_(publication_ids)))
        connection.execute(delete(Categoria).where(Categoria.categoria_id.in_(category_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id == site_id))
        connection.execute(delete(Plantilla).where(Plantilla.plantilla_id == template_id))


def test_public_changes_are_serialized_per_site() -> None:
    engine = get_test_engine()
    first_finished = threading.Event()
    release_first_transaction = threading.Event()
    second_finished = threading.Event()
    failures: queue.Queue[BaseException] = queue.Queue()
    revisions: queue.Queue[int] = queue.Queue()
    site_id: UUID | None = None
    template_id: UUID | None = None

    try:
        with Session(engine) as setup_session:
            with setup_session.begin():
                site_id, first_id, second_id, template_id = create_concurrency_fixture(setup_session)

        def publish_first() -> None:
            try:
                with Session(engine) as session:
                    with session.begin():
                        publication, revision = publish_draft(
                            session, publicacion_id=first_id, revision_esperada=1
                        )
                        assert publication.estado == "PUBLICADA"
                        revisions.put(revision)
                        first_finished.set()
                        if not release_first_transaction.wait(timeout=10):
                            raise TimeoutError("La primera transaccion no recibio liberacion.")
            except BaseException as error:
                failures.put(error)

        def publish_second() -> None:
            try:
                if not first_finished.wait(timeout=10):
                    raise TimeoutError("La primera transaccion no obtuvo el bloqueo.")
                with Session(engine) as session:
                    with session.begin():
                        publication, revision = publish_draft(
                            session, publicacion_id=second_id, revision_esperada=1
                        )
                        assert publication.estado == "PUBLICADA"
                        revisions.put(revision)
                second_finished.set()
            except BaseException as error:
                failures.put(error)

        first_thread = threading.Thread(target=publish_first, daemon=True)
        second_thread = threading.Thread(target=publish_second, daemon=True)
        first_thread.start()
        assert first_finished.wait(timeout=10)
        second_thread.start()
        time.sleep(0.5)
        assert not second_finished.is_set(), "La segunda transaccion no espero el bloqueo del sitio."
        release_first_transaction.set()
        first_thread.join(timeout=10)
        second_thread.join(timeout=10)
        assert not first_thread.is_alive()
        assert not second_thread.is_alive()
        if not failures.empty():
            raise failures.get()

        with Session(engine) as verification_session:
            site = verification_session.get(Sitio, site_id)
            rows = list(
                verification_session.scalars(
                    select(RevisionSitio)
                    .where(RevisionSitio.sitio_id == site_id)
                    .order_by(RevisionSitio.revision_sitio)
                )
            )
            assert sorted(list(revisions.queue)) == [1, 2]
            assert site is not None
            assert site.revision_actual == 2
            assert [row.revision_sitio for row in rows] == [1, 2]
            assert all(
                row.checksum_snapshot
                == hashlib.sha256(canonicalize_snapshot(row.snapshot_publico)).hexdigest()
                for row in rows
            )
            assert verification_session.scalar(
                select(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id == site_id)
            ) is None
            assert verification_session.scalar(
                select(OrdenDespliegue).where(OrdenDespliegue.sitio_id == site_id)
            ) is None
            assert verification_session.scalar(select(EntregaPendiente)) is None
    finally:
        if site_id is not None and template_id is not None:
            cleanup_fixture(engine, site_id, template_id)
        engine.dispose()


def test_template_updates_are_serialized_by_optimistic_revision() -> None:
    engine = get_test_engine()
    site_id: UUID | None = None
    template_id: UUID | None = None
    failures: queue.Queue[BaseException] = queue.Queue()
    outcomes: queue.Queue[str] = queue.Queue()
    start = threading.Event()

    try:
        with Session(engine) as setup_session:
            with setup_session.begin():
                site_id, first_id, _, template_id = create_concurrency_fixture(setup_session)
                publish_draft(setup_session, publicacion_id=first_id, revision_esperada=1)

        def update(color: str) -> None:
            try:
                if not start.wait(timeout=10):
                    raise TimeoutError("Las actualizaciones no recibieron la senal de inicio.")
                with Session(engine) as session:
                    with session.begin():
                        update_standard_template(
                            session,
                            revision_esperada=1,
                            estructura={
                                "secciones": ["titulo", "contenido"],
                                "tema": {"color_principal": color, "ancho_contenido_px": 760},
                            },
                        )
                outcomes.put("updated")
            except StaleRevisionError:
                outcomes.put("stale")
            except BaseException as error:
                failures.put(error)

        first_thread = threading.Thread(target=update, args=("#112233",), daemon=True)
        second_thread = threading.Thread(target=update, args=("#445566",), daemon=True)
        first_thread.start()
        second_thread.start()
        start.set()
        first_thread.join(timeout=10)
        second_thread.join(timeout=10)
        assert not first_thread.is_alive()
        assert not second_thread.is_alive()
        if not failures.empty():
            raise failures.get()
        assert sorted(list(outcomes.queue)) == ["stale", "updated"]

        with Session(engine) as verification_session:
            template = verification_session.get(Plantilla, template_id)
            site = verification_session.get(Sitio, site_id)
            assert template is not None
            assert site is not None
            assert template.revision_plantilla == 2
            assert site.revision_actual == 2
    finally:
        if site_id is not None and template_id is not None:
            cleanup_fixture(engine, site_id, template_id)
        engine.dispose()


def test_publication_and_template_update_keep_snapshots_consistent() -> None:
    engine = get_test_engine()
    site_id: UUID | None = None
    template_id: UUID | None = None
    failures: queue.Queue[BaseException] = queue.Queue()
    start = threading.Event()

    try:
        with Session(engine) as setup_session:
            with setup_session.begin():
                site_id, first_id, _, template_id = create_concurrency_fixture(setup_session)

        def publish() -> None:
            try:
                if not start.wait(timeout=10):
                    raise TimeoutError("La publicacion no recibio la senal de inicio.")
                with Session(engine) as session:
                    with session.begin():
                        publish_draft(session, publicacion_id=first_id, revision_esperada=1)
            except BaseException as error:
                failures.put(error)

        def update_template() -> None:
            try:
                if not start.wait(timeout=10):
                    raise TimeoutError("La plantilla no recibio la senal de inicio.")
                with Session(engine) as session:
                    with session.begin():
                        update_standard_template(
                            session,
                            revision_esperada=1,
                            estructura={
                                "secciones": ["titulo", "contenido"],
                                "tema": {"color_principal": "#123456", "ancho_contenido_px": 800},
                            },
                        )
            except BaseException as error:
                failures.put(error)

        publication_thread = threading.Thread(target=publish, daemon=True)
        template_thread = threading.Thread(target=update_template, daemon=True)
        publication_thread.start()
        template_thread.start()
        start.set()
        publication_thread.join(timeout=10)
        template_thread.join(timeout=10)
        assert not publication_thread.is_alive()
        assert not template_thread.is_alive()
        if not failures.empty():
            raise failures.get()

        with Session(engine) as verification_session:
            site = verification_session.get(Sitio, site_id)
            template = verification_session.get(Plantilla, template_id)
            assert site is not None
            assert template is not None
            current = verification_session.get(RevisionSitio, (site_id, site.revision_actual))
            assert current is not None
            assert current.snapshot_publico["plantilla"]["estructura"] == template.estructura
            assert current.checksum_snapshot == hashlib.sha256(
                canonicalize_snapshot(current.snapshot_publico)
            ).hexdigest()
    finally:
        if site_id is not None and template_id is not None:
            cleanup_fixture(engine, site_id, template_id)
        engine.dispose()
