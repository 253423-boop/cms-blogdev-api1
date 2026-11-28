"""Servicio y runner de migración relacional atómica para CMS BlogDev.

Transfiere publicaciones y categorías de BlogDev Staging a BlogDev en una
sola transacción PostgreSQL, garantizando la resolución simultánea de claves
foráneas compuestas y la creación de la revisión oficial de BlogDev.
"""

import hashlib
from typing import Any
from uuid import UUID

import rfc8785
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import Categoria, Publicacion, RevisionSitio, Sitio
from app.repository.editorial import list_sites
from app.services.revisiones import create_public_revision

BLOGDEV_ID = UUID("32ccad9c-7664-49b9-9b74-c06c6cca03e7")
STAGING_ID = UUID("c0ffee00-0000-4000-8000-000000000001")
LANDING_ID = UUID("2220a776-6889-409d-bdfc-1061c8577270")
CAT_STAGING_ID = UUID("0e5d0711-c383-4687-8ddc-109f2f4878e6")
NEW_CAT_ID = UUID("ee000000-0000-4000-8000-000000000001")

PUB_BORRADOR = UUID("14b1f32c-bb1f-4e1e-acb0-c25e4f7c1bdb")
PUBS_CON_CATEGORIA = [
    UUID("8c16e243-e98b-4fc9-96d4-c638fbae330c"),  # PUBLICADA
    UUID("650d646d-bcb7-4f48-947b-a8db4b205803"),  # ARCHIVADA 1
    UUID("bee0215e-f559-4f62-b314-ccb05e87be76"),  # ARCHIVADA 2
    UUID("165ebcb7-b5c2-4920-8211-95881665b17c"),  # ARCHIVADA 3
]

CONFIRMED_PUBS = {
    "borrador": PUB_BORRADOR,
    "publicada": PUBS_CON_CATEGORIA[0],
    "arch1": PUBS_CON_CATEGORIA[1],
    "arch2": PUBS_CON_CATEGORIA[2],
    "arch3": PUBS_CON_CATEGORIA[3],
}


def execute_atomic_editorial_migration(session: Session) -> dict[str, Any]:
    """Ejecuta la migración relacional completa dentro de una transacción activa.
    
    No realiza commit propio: delega el control de la transacción al llamador
    para permitir validaciones pre-commit y rollback seguro en caso de fallo.
    """
    # -------------------------------------------------------------
    # FASE 1: Verificaciones Previas (Pre-Flight Checks)
    # -------------------------------------------------------------
    staging_site = session.get(Sitio, STAGING_ID)
    if staging_site is None:
        raise ValueError("El sitio BlogDev Staging no existe en la base de datos.")

    blogdev_site = session.get(Sitio, BLOGDEV_ID)
    if blogdev_site is None:
        raise ValueError("El sitio BlogDev no existe en la base de datos.")

    pubs_staging = session.scalars(
        select(Publicacion).where(Publicacion.sitio_id == STAGING_ID)
    ).all()
    if len(pubs_staging) != 5:
        raise ValueError(
            f"Pre-check fallido: Se esperaban 5 publicaciones en Staging, encontradas {len(pubs_staging)}."
        )

    pubs_blogdev = session.scalars(
        select(Publicacion).where(Publicacion.sitio_id == BLOGDEV_ID)
    ).all()
    if len(pubs_blogdev) != 0:
        raise ValueError(
            f"Pre-check fallido: BlogDev debe tener 0 publicaciones iniciales, encontradas {len(pubs_blogdev)}."
        )

    # -------------------------------------------------------------
    # FASE 2: Transferencia Relacional Atómica
    # -------------------------------------------------------------
    # 1. Crear categoría General en BlogDev
    nueva_categoria = Categoria(
        categoria_id=NEW_CAT_ID,
        sitio_id=BLOGDEV_ID,
        nombre="General",
        nombre_normalizado="general",
        slug="general",
        descripcion="Categoría general para publicaciones migradas de BlogDev",
        revision_categoria=1,
    )
    session.add(nueva_categoria)
    session.flush()

    # 2. Reasignar publicaciones con categoría en UNA SOLA sentencia SQL atómica
    # Satisface fk_publicaciones_categoria_mismo_sitio instantáneamente
    stmt_pubs_con_cat = (
        update(Publicacion)
        .where(
            Publicacion.sitio_id == STAGING_ID,
            Publicacion.categoria_id == CAT_STAGING_ID,
            Publicacion.publicacion_id.in_(PUBS_CON_CATEGORIA),
        )
        .values(
            sitio_id=BLOGDEV_ID,
            categoria_id=NEW_CAT_ID,
            actualizada_en=func.now(),
        )
    )
    res_con_cat = session.execute(stmt_pubs_con_cat)
    if res_con_cat.rowcount != 4:
        raise ValueError(
            f"Error al reasignar publicaciones con categoría: esperadas 4 filas, actualizadas {res_con_cat.rowcount}."
        )

    # 3. Reasignar borrador sin categoría en una sentencia SQL atómica
    stmt_borrador = (
        update(Publicacion)
        .where(
            Publicacion.sitio_id == STAGING_ID,
            Publicacion.publicacion_id == PUB_BORRADOR,
            Publicacion.categoria_id.is_(None),
        )
        .values(
            sitio_id=BLOGDEV_ID,
            actualizada_en=func.now(),
        )
    )
    res_borrador = session.execute(stmt_borrador)
    if res_borrador.rowcount != 1:
        raise ValueError(
            f"Error al reasignar borrador sin categoría: esperada 1 fila, actualizadas {res_borrador.rowcount}."
        )

    # 4. Registrar Landing Profesional como sitio estático activo
    landing = session.get(Sitio, LANDING_ID)
    if landing is None:
        landing = Sitio(
            sitio_id=LANDING_ID,
            slug="landing-profesional",
            nombre="Landing Profesional",
            url_publica=None,
            editorial_habilitado=False,
            activo=True,
            revision_actual=0,
        )
        session.add(landing)
    else:
        landing.activo = True
        landing.editorial_habilitado = False

    # 5. Desactivar BlogDev Staging operacionalmente
    staging_site.activo = False
    staging_site.editorial_habilitado = False
    staging_site.nombre = "BlogDev Staging (Archivado)"
    session.flush()

    # -------------------------------------------------------------
    # FASE 3: Generación de la Revisión Pública Oficial de BlogDev
    # -------------------------------------------------------------
    # create_public_revision incrementa site.revision_actual, genera snapshot y guarda RevisionSitio
    revision_oficial = create_public_revision(session, blogdev_site, motivo="migracion_inicial")

    # -------------------------------------------------------------
    # FASE 4: Verificaciones Posteriores (Post-Flight Checks)
    # -------------------------------------------------------------
    # Aserción A: Conteo de publicaciones en snapshot (exactamente 1, la PUBLICADA)
    snapshot = revision_oficial.snapshot_publico
    publicaciones_snapshot = snapshot.get("publicaciones", [])
    if len(publicaciones_snapshot) != 1:
        raise ValueError(
            f"El snapshot público debe contener exactamente 1 publicación, contiene {len(publicaciones_snapshot)}."
        )

    art_pub = publicaciones_snapshot[0]
    if art_pub.get("slug") != "staging-e2e-1794787854":
        raise ValueError(f"El slug publicado en snapshot es inesperado: {art_pub.get('slug')}.")

    # Aserción B: Exclusión estricta de BORRADOR y ARCHIVADAS
    slugs_en_snapshot = {art.get("slug") for art in publicaciones_snapshot}
    if "staging-e2e-1794784321" in slugs_en_snapshot:
        raise ValueError("Violación: El BORRADOR fue incluido indebidamente en el snapshot público.")
    if (
        "staging-e2e-1794789601" in slugs_en_snapshot
        or "staging-e2e-1794800841" in slugs_en_snapshot
        or "staging-e2e-1794804091" in slugs_en_snapshot
    ):
        raise ValueError("Violación: Publicaciones ARCHIVADAS fueron incluidas en el snapshot público.")

    # Aserción C: Integridad de checksum SHA-256 conforme a RFC 8785
    canonical_bytes = rfc8785.dumps(snapshot)
    computed_checksum = hashlib.sha256(canonical_bytes).hexdigest()
    if revision_oficial.checksum_snapshot != computed_checksum:
        raise ValueError(
            f"Checksum corrupto: esperado {computed_checksum}, registrado {revision_oficial.checksum_snapshot}."
        )

    # Aserción D: Versión actual del sitio y revisión coherentes
    if blogdev_site.revision_actual != 1:
        raise ValueError(f"revision_actual de BlogDev incorrecta: {blogdev_site.revision_actual}.")
    if revision_oficial.revision_sitio != 1:
        raise ValueError(f"revision_sitio de RevisionSitio incorrecta: {revision_oficial.revision_sitio}.")

    # Aserción E: Listado administrativo de sitios activos
    sitios_activos = list_sites(session, solo_activos=True)
    if len(sitios_activos) != 2:
        raise ValueError(
            f"list_sites(solo_activos=True) debe retornar exactamente 2 sitios, retornó {len(sitios_activos)}."
        )

    slugs_activos = {s.slug for s in sitios_activos}
    if slugs_activos != {"blogdev", "landing-profesional"}:
        raise ValueError(f"Slugs activos inesperados: {slugs_activos}.")

    # Aserción F: Preservación histórica de Staging
    st_check = session.get(Sitio, STAGING_ID)
    if st_check is None or st_check.activo is not False:
        raise ValueError("Staging debe existir con activo=False.")

    return {
        "resultado": "EXITO",
        "sitios_activos": list(slugs_activos),
        "blogdev_revision": blogdev_site.revision_actual,
        "checksum_snapshot": computed_checksum,
        "publicacion_publicada_slug": art_pub.get("slug"),
        "articulos_en_snapshot": len(publicaciones_snapshot),
    }
