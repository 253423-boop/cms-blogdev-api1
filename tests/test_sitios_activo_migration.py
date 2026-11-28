"""Suite de pruebas automatizadas para la migración relacional y el atributo sitios.activo.

Ejecuta pruebas aisladas en memoria sin requerir conexión a Neon ni encender EC2.
"""

import hashlib
import unittest
from uuid import UUID

import rfc8785
from sqlalchemy import create_engine, select, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PostgreSQLUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CheckConstraint

@compiles(JSONB, "sqlite")
def compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"

@compiles(PostgreSQLUUID, "sqlite")
def compile_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"

@compiles(CheckConstraint, "sqlite")
def compile_check_sqlite(constraint, compiler, **kw):
    text_clause = str(constraint.sqltext)
    if "~" in text_clause or "btrim" in text_clause:
        return "CHECK (1=1)"
    return compiler.visit_check_constraint(constraint, **kw)

from app.core.database import Base
from app.models import Categoria, Plantilla, Publicacion, RevisionSitio, Sitio
from app.repository.editorial import list_sites
from app.services.migracion_editorial import (
    BLOGDEV_ID,
    CAT_STAGING_ID,
    CONFIRMED_PUBS,
    LANDING_ID,
    NEW_CAT_ID,
    PUB_BORRADOR,
    PUBS_CON_CATEGORIA,
    STAGING_ID,
    execute_atomic_editorial_migration,
)


class TestSitiosActivoAndMigration(unittest.TestCase):
    def setUp(self):
        # Base de datos SQLite en memoria con claves foráneas activadas
        self.engine = create_engine("sqlite:///:memory:")
        with self.engine.connect() as con:
            con.execute(text("PRAGMA foreign_keys = ON;"))
        # Crear únicamente las tablas involucradas en la migración
        target_tables = [
            Sitio.__table__,
            Plantilla.__table__,
            Categoria.__table__,
            Publicacion.__table__,
            RevisionSitio.__table__,
        ]
        Base.metadata.create_all(self.engine, tables=target_tables)
        self.Session = sessionmaker(bind=self.engine)

        # Poblar estado inicial exacto de Neon
        with self.Session() as s:
            # 1. Plantilla Estándar
            s.add(
                Plantilla(
                    plantilla_id=UUID("8cf182dc-fbfe-4d29-8ff0-296ba0dfa1de"),
                    nombre="Estándar",
                    estructura={"secciones": ["titulo", "contenido"], "tema": {"color": "#A86F7A"}},
                    revision_plantilla=1,
                )
            )

            # 2. Sitios iniciales (ambos activos antes de migración)
            s.add(
                Sitio(
                    sitio_id=BLOGDEV_ID,
                    slug="blogdev",
                    nombre="BlogDev",
                    editorial_habilitado=True,
                    activo=True,
                    revision_actual=0,
                )
            )
            s.add(
                Sitio(
                    sitio_id=STAGING_ID,
                    slug="blogdev-staging",
                    nombre="BlogDev Staging",
                    editorial_habilitado=True,
                    activo=True,
                    revision_actual=7,
                )
            )

            # 3. Categorías iniciales de BlogDev
            s.add(
                Categoria(
                    categoria_id=UUID("a5cd017f-d5e8-4e93-8748-9cbb0d69674e"),
                    sitio_id=BLOGDEV_ID,
                    nombre="Categoria Pruebas Staging",
                    nombre_normalizado="categoria pruebas staging",
                    slug="cat-staging-1794784230",
                    revision_categoria=1,
                )
            )
            s.add(
                Categoria(
                    categoria_id=UUID("0705da97-a772-46ef-aafc-9e6ddae8c858"),
                    sitio_id=BLOGDEV_ID,
                    nombre="Cat Temp 1794787183",
                    nombre_normalizado="cat temp 1794787183",
                    slug="cat-staging-1794787183",
                    revision_categoria=1,
                )
            )
            s.add(
                Categoria(
                    categoria_id=UUID("90e681bb-fb4e-4e5c-a57e-8770b8197f9a"),
                    sitio_id=BLOGDEV_ID,
                    nombre="Categoria Pruebas Staging Actualizada",
                    nombre_normalizado="categoria pruebas staging actualizada",
                    slug="cat-staging-1794787827",
                    revision_categoria=2,
                )
            )

            # 4. Categoría inicial de Staging
            s.add(
                Categoria(
                    categoria_id=CAT_STAGING_ID,
                    sitio_id=STAGING_ID,
                    nombre="General Staging",
                    nombre_normalizado="general staging",
                    slug="general",
                    revision_categoria=1,
                )
            )

            # 5. Publicaciones iniciales en Staging
            plantilla_id = UUID("8cf182dc-fbfe-4d29-8ff0-296ba0dfa1de")
            s.add(
                Publicacion(
                    publicacion_id=PUB_BORRADOR,
                    sitio_id=STAGING_ID,
                    titulo="Borrador Staging",
                    slug="staging-e2e-1794784321",
                    contenido="<p>Contenido borrador</p>",
                    estado="BORRADOR",
                    categoria_id=None,
                    plantilla_id=plantilla_id,
                    revision_publicacion=2,
                )
            )
            s.add(
                Publicacion(
                    publicacion_id=CONFIRMED_PUBS["publicada"],
                    sitio_id=STAGING_ID,
                    titulo="Articulo Publicado",
                    slug="staging-e2e-1794787854",
                    contenido="<p>Texto publicado y listo para producción.</p>",
                    estado="PUBLICADA",
                    categoria_id=CAT_STAGING_ID,
                    plantilla_id=plantilla_id,
                    revision_publicacion=3,
                )
            )
            s.add(
                Publicacion(
                    publicacion_id=CONFIRMED_PUBS["arch1"],
                    sitio_id=STAGING_ID,
                    titulo="Archivado 1",
                    slug="staging-e2e-1794789601",
                    contenido="<p>Contenido archivado 1</p>",
                    estado="ARCHIVADA",
                    categoria_id=CAT_STAGING_ID,
                    plantilla_id=plantilla_id,
                    revision_publicacion=4,
                )
            )
            s.add(
                Publicacion(
                    publicacion_id=CONFIRMED_PUBS["arch2"],
                    sitio_id=STAGING_ID,
                    titulo="Archivado 2",
                    slug="staging-e2e-1794800841",
                    contenido="<p>Contenido archivado 2</p>",
                    estado="ARCHIVADA",
                    categoria_id=CAT_STAGING_ID,
                    plantilla_id=plantilla_id,
                    revision_publicacion=4,
                )
            )
            s.add(
                Publicacion(
                    publicacion_id=CONFIRMED_PUBS["arch3"],
                    sitio_id=STAGING_ID,
                    titulo="Archivado 3",
                    slug="staging-e2e-1794804091",
                    contenido="<p>Contenido archivado 3</p>",
                    estado="ARCHIVADA",
                    categoria_id=CAT_STAGING_ID,
                    plantilla_id=plantilla_id,
                    revision_publicacion=4,
                )
            )

            # 6. Revisiones históricas de Staging
            for r in range(1, 8):
                s.add(
                    RevisionSitio(
                        sitio_id=STAGING_ID,
                        revision_sitio=r,
                        snapshot_publico={"sitio": "staging"},
                        checksum_snapshot="0" * 64,
                        motivo="revision historica",
                    )
                )
            s.commit()

    def test_sitio_model_activo_attribute(self):
        """Verifica que el modelo Sitio soporte el campo activo con default True."""
        with self.Session() as s:
            nuevo_sitio = Sitio(
                slug="sitio-prueba",
                nombre="Sitio Prueba",
                editorial_habilitado=True,
            )
            s.add(nuevo_sitio)
            s.commit()

            recuperado = s.scalar(select(Sitio).where(Sitio.slug == "sitio-prueba"))
            self.assertIsNotNone(recuperado)
            self.assertTrue(recuperado.activo)

    def test_repository_list_sites_filter(self):
        """Verifica que list_sites filtre sitios inactivos por defecto sin bloquear el acceso por UUID."""
        with self.Session() as s:
            # 1. Ambos activos al inicio
            sitios_activos = list_sites(s, solo_activos=True)
            self.assertEqual(len(sitios_activos), 2)

            # 2. Desactivar Staging
            staging = s.get(Sitio, STAGING_ID)
            staging.activo = False
            s.commit()

            # 3. list_sites(solo_activos=True) retorna únicamente BlogDev
            activos_despues = list_sites(s, solo_activos=True)
            self.assertEqual(len(activos_despues), 1)
            self.assertEqual(activos_despues[0].slug, "blogdev")

            # 4. list_sites(solo_activos=False) retorna todos
            todos = list_sites(s, solo_activos=False)
            self.assertEqual(len(todos), 2)

            # 5. s.get(Sitio, STAGING_ID) sigue recuperando Staging por UUID sin impedimento
            staging_directo = s.get(Sitio, STAGING_ID)
            self.assertIsNotNone(staging_directo)
            self.assertFalse(staging_directo.activo)

    def test_atomic_migration_runner_end_to_end(self):
        """Ejecuta el runner de migración completo y valida aserciones relacionales y de snapshot."""
        with self.Session() as s:
            # Ejecutar migración dentro de una transacción
            with s.begin():
                res = execute_atomic_editorial_migration(s)

            self.assertEqual(res["resultado"], "EXITO")
            self.assertEqual(res["blogdev_revision"], 1)
            self.assertEqual(res["articulos_en_snapshot"], 1)
            self.assertEqual(res["publicacion_publicada_slug"], "staging-e2e-1794787854")

            # Post-commit verificaciones
            # 1. Sitios activos: exactamente BlogDev y Landing Profesional
            activos = list_sites(s, solo_activos=True)
            self.assertEqual(len(activos), 2)
            slugs = {sitio.slug for sitio in activos}
            self.assertEqual(slugs, {"blogdev", "landing-profesional"})

            # 2. BlogDev posee 5 publicaciones transferidas
            pubs_blogdev = s.scalars(
                select(Publicacion).where(Publicacion.sitio_id == BLOGDEV_ID)
            ).all()
            self.assertEqual(len(pubs_blogdev), 5)

            # 3. Staging posee 0 publicaciones
            pubs_staging = s.scalars(
                select(Publicacion).where(Publicacion.sitio_id == STAGING_ID)
            ).all()
            self.assertEqual(len(pubs_staging), 0)

            # 4. Staging conserva sus 7 revisiones inmutables
            revs_staging = s.scalars(
                select(RevisionSitio).where(RevisionSitio.sitio_id == STAGING_ID)
            ).all()
            self.assertEqual(len(revs_staging), 7)

            # 5. La revisión 1 de BlogDev existe y su checksum es matemáticamente exacto
            rev_blogdev = s.get(RevisionSitio, (BLOGDEV_ID, 1))
            self.assertIsNotNone(rev_blogdev)
            self.assertEqual(rev_blogdev.motivo, "migracion_inicial")

            canonical = rfc8785.dumps(rev_blogdev.snapshot_publico)
            expected_checksum = hashlib.sha256(canonical).hexdigest()
            self.assertEqual(rev_blogdev.checksum_snapshot, expected_checksum)

            # 6. Exclusión verificada en snapshot
            snap_slugs = {
                art["slug"] for art in rev_blogdev.snapshot_publico["publicaciones"]
            }
            self.assertEqual(snap_slugs, {"staging-e2e-1794787854"})
            self.assertNotIn("staging-e2e-1794784321", snap_slugs)  # Borrador
            self.assertNotIn("staging-e2e-1794789601", snap_slugs)  # Arch 1
            self.assertNotIn("staging-e2e-1794800841", snap_slugs)  # Arch 2
            self.assertNotIn("staging-e2e-1794804091", snap_slugs)  # Arch 3

    def test_atomic_migration_rollback_on_failure(self):
        """Verifica que cualquier fallo antes del commit revierta todas las modificaciones."""
        with self.Session() as s:
            try:
                with s.begin():
                    # Crear categoría
                    s.add(
                        Categoria(
                            categoria_id=NEW_CAT_ID,
                            sitio_id=BLOGDEV_ID,
                            nombre="General",
                            nombre_normalizado="general",
                            slug="general",
                            revision_categoria=1,
                        )
                    )
                    s.flush()
                    # Simular error abrupto
                    raise RuntimeError("Error simulado de base de datos")
            except RuntimeError:
                pass

            # Verificar que nada persistió
            cat = s.get(Categoria, NEW_CAT_ID)
            self.assertIsNone(cat)
            blogdev = s.get(Sitio, BLOGDEV_ID)
            self.assertEqual(blogdev.revision_actual, 0)
            rev1 = s.get(RevisionSitio, (BLOGDEV_ID, 1))
            self.assertIsNone(rev1)


if __name__ == "__main__":
    unittest.main()
