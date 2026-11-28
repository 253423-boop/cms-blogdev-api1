"""Script CLI de compensación y recuperación post-commit para CMS BlogDev.

Restaura las publicaciones a BlogDev Staging respetando la inmutabilidad de revisiones,
claves foráneas compuestas y la condición categoria_id = NULL del borrador.

Por defecto ejecuta en modo --dry-run (con ROLLBACK).
Para persistir los cambios requiere:
    python scripts/run_compensation_recovery.py --commit --confirm-rollback CONFIRMAR_RECUPERACION
"""

import argparse
import sys
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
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


def execute_compensation_recovery(session: Session) -> dict[str, Any]:
    """Ejecuta la compensación y recuperación dentro de la transacción activa."""
    blogdev = session.get(Sitio, BLOGDEV_ID)
    staging = session.get(Sitio, STAGING_ID)
    landing = session.get(Sitio, LANDING_ID)

    if not blogdev or not staging:
        raise ValueError("No se encontraron los sitios requeridos (BlogDev o Staging).")

    # 1. Reasignar publicaciones con categoría a Staging en una única sentencia atómica
    stmt_con_cat = (
        update(Publicacion)
        .where(
            Publicacion.sitio_id == BLOGDEV_ID,
            Publicacion.publicacion_id.in_(PUBS_CON_CATEGORIA),
        )
        .values(
            sitio_id=STAGING_ID,
            categoria_id=CAT_STAGING_ID,
            actualizada_en=func.now(),
        )
    )
    res_con_cat = session.execute(stmt_con_cat)
    if res_con_cat.rowcount != 4:
        raise ValueError(
            f"Compensación abortada: Se esperaban 4 publicaciones con categoría, actualizadas {res_con_cat.rowcount}."
        )

    # 2. Reasignar publicación BORRADOR a Staging conservando categoria_id = NULL
    stmt_borrador = (
        update(Publicacion)
        .where(
            Publicacion.sitio_id == BLOGDEV_ID,
            Publicacion.publicacion_id == PUB_BORRADOR,
        )
        .values(
            sitio_id=STAGING_ID,
            categoria_id=None,
            actualizada_en=func.now(),
        )
    )
    res_borrador = session.execute(stmt_borrador)
    if res_borrador.rowcount != 1:
        raise ValueError(
            f"Compensación abortada: Se esperaba 1 borrador, actualizadas {res_borrador.rowcount}."
        )

    # 3. Reactivar Staging operacionalmente
    staging.activo = True
    staging.editorial_habilitado = True
    staging.nombre = "BlogDev Staging"

    # 4. Remover o desactivar Landing Profesional
    if landing:
        session.delete(landing)

    # 5. Remover categoría temporal 'General' de BlogDev
    cat_blogdev = session.get(Categoria, NEW_CAT_ID)
    if cat_blogdev:
        session.delete(cat_blogdev)

    session.flush()

    # 6. Generar revisión compensatoria en BlogDev respetando inmutabilidad
    rev_compensatoria = create_public_revision(
        session, blogdev, motivo="compensacion_reversion_migracion"
    )

    # Validaciones post-recuperación
    sitios_activos = list_sites(session, solo_activos=True)
    slugs_activos = {s.slug for s in sitios_activos}

    return {
        "resultado": "COMPENSACION_EXITOSA",
        "sitios_activos": list(slugs_activos),
        "staging_revision": staging.revision_actual,
        "blogdev_revision": blogdev.revision_actual,
        "revision_compensatoria_id": rev_compensatoria.revision_sitio,
        "articulos_en_snapshot_blogdev": len(rev_compensatoria.snapshot_publico.get("publicaciones", [])),
    }


def main():
    parser = argparse.ArgumentParser(description="Runner de Compensación y Recuperación Post-Commit (CMS BlogDev)")
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Confirma la transacción de compensación en la base de datos.",
    )
    parser.add_argument(
        "--confirm-rollback",
        type=str,
        default="",
        help="Cadena de confirmación obligatoria: 'CONFIRMAR_RECUPERACION'",
    )
    args = parser.parse_args()

    settings = get_settings()
    db_url = settings.database_url
    if not db_url:
        print("ERROR: DATABASE_URL no está configurada.", file=sys.stderr)
        sys.exit(1)

    masked_url = str(db_url).split("@")[-1] if "@" in str(db_url) else "..."
    print(f"Iniciando procedimiento de recuperación contra: ...@{masked_url}")

    if args.commit:
        if args.confirm_rollback != "CONFIRMAR_RECUPERACION":
            print(
                "ERROR DE SEGURIDAD: Para confirmar la recuperación debe especificar exactamente:\n"
                "  --confirm-rollback CONFIRMAR_RECUPERACION",
                file=sys.stderr,
            )
            sys.exit(1)
        print("MODO COMMIT: Los cambios de recuperación serán persistidos.")
    else:
        print("MODO DRY-RUN: La transacción ejecutará todas las sentencias y finalizará con ROLLBACK.")

    engine = create_engine(db_url)
    with Session(engine) as session:
        try:
            res = execute_compensation_recovery(session)
            print("\nResultado de la compensación:")
            for k, v in res.items():
                print(f"  {k}: {v}")

            if args.commit:
                session.commit()
                print("\nTRANSACTION COMMITTED: Procedimiento de recuperación persistido con éxito.")
            else:
                session.rollback()
                print("\nTRANSACTION ROLLED BACK: Modo dry-run completado sin mutaciones permanentes.")
        except Exception as e:
            session.rollback()
            print(f"\nERROR CRÍTICO DURANTE LA RECUPERACIÓN: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
