"""CLI Runner para la ejecución de la migración relacional atómica del CMS BlogDev.

Garantías de Seguridad:
1. --dry-run (por defecto) ejecuta ROLLBACK absoluto y nunca puede realizar COMMIT.
2. --commit exige de forma obligatoria el argumento de salvaguarda --confirm-commit CONFIRMAR_MIGRACION.
"""

import argparse
import sys
from app.core.database import get_session_factory
from app.services.migracion_editorial import execute_atomic_editorial_migration


def main() -> None:
    parser = argparse.ArgumentParser(description="Ejecutor de Migración Relacional Atómica CMS BlogDev")
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Aplica y confirma (COMMIT) los cambios en la base de datos. Requiere --confirm-commit CONFIRMAR_MIGRACION.",
    )
    parser.add_argument(
        "--confirm-commit",
        type=str,
        default="",
        help="Salvaguarda obligatoria para confirmar commit: debe ser exactamente 'CONFIRMAR_MIGRACION'.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Ejecuta la migración y verifica todas las aserciones ejecutando ROLLBACK al final.",
    )
    args = parser.parse_args()

    # Si no se pasó --commit, se fuerza --dry-run
    is_commit_mode = bool(args.commit)

    if is_commit_mode:
        if args.confirm_commit != "CONFIRMAR_MIGRACION":
            print(
                "SEGURIDAD ACTIVADA: Se especificó --commit pero falta la salvaguarda obligatoria.\n"
                "Para confirmar la persistencia real, debe agregar:\n"
                "  --confirm-commit CONFIRMAR_MIGRACION\n"
                "Operación abortada sin tocar la base de datos.",
                file=sys.stderr,
            )
            sys.exit(1)

    session_factory = get_session_factory()
    with session_factory() as session:
        try:
            print("=== INICIANDO MIGRACIÓN RELACIONAL ATÓMICA ===")
            if is_commit_mode:
                assert args.confirm_commit == "CONFIRMAR_MIGRACION", "Salvaguarda de commit no verificada."
                print("MODO: PERSISTENCIA REAL (--commit y salvaguarda verificadas)")
                res = execute_atomic_editorial_migration(session)
                session.commit()
                print("MIGRACIÓN APLICADA Y PERSISTIDA CON ÉXITO:")
                for k, v in res.items():
                    print(f"  {k}: {v}")
            else:
                print("MODO: DRY-RUN / SIMULACIÓN TRANSACCIONAL")
                print("Garantía: Todo cambio será descartado mediante ROLLBACK explícito.")
                res = execute_atomic_editorial_migration(session)
                session.rollback()
                print("DRY-RUN EXITOSO: Todas las aserciones y restricciones pasaron satisfactoriamente.")
                print("Transacción revertida mediante ROLLBACK (cero persistencia).")
                for k, v in res.items():
                    print(f"  {k}: {v}")
        except Exception as e:
            session.rollback()
            print(f"ERROR DURANTE LA MIGRACIÓN: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
