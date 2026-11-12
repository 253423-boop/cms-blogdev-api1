from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.engine import Connection, make_url


MigrationEnvironment = Literal["development", "test", "production"]

_EXPECTED_DATABASES: dict[MigrationEnvironment, str] = {
    "development": "cms_blogdev",
    "test": "cms_blogdev_test",
    "production": "cms_blogdev",
}


class MigrationTargetError(RuntimeError):
    """Raised when Alembic does not have an explicit, safe database target."""


@dataclass(frozen=True)
class MigrationTarget:
    environment: MigrationEnvironment
    database_url: str
    database_name: str


def resolve_migration_target(
    *,
    environment: str | None,
    database_url: str | None,
    test_database_url: str | None,
) -> MigrationTarget:
    """Resolve Alembic's target without falling back between environments."""
    normalized_environment = environment.strip().casefold() if isinstance(environment, str) else ""
    if normalized_environment not in _EXPECTED_DATABASES:
        raise MigrationTargetError("ALEMBIC_TARGET must be 'development', 'test', or 'production'.")

    target_environment: MigrationEnvironment = normalized_environment  # type: ignore[assignment]
    selected_url = database_url if target_environment in ("development", "production") else test_database_url
    selected_variable = "DATABASE_URL" if target_environment in ("development", "production") else "TEST_DATABASE_URL"
    if not isinstance(selected_url, str) or not selected_url.strip():
        raise MigrationTargetError(f"{selected_variable} must be configured for ALEMBIC_TARGET={target_environment}.")

    normalized_url = selected_url.strip()
    if normalized_url.startswith("postgres://"):
        normalized_url = "postgresql+psycopg://" + normalized_url[len("postgres://"):]
    elif normalized_url.startswith("postgresql://") and not normalized_url.startswith("postgresql+"):
        normalized_url = "postgresql+psycopg://" + normalized_url[len("postgresql://"):]

    try:
        parsed_url = make_url(normalized_url)
    except Exception as error:
        raise MigrationTargetError(f"{selected_variable} must be a valid PostgreSQL URL.") from error

    expected_databases = (
        {"cms_blogdev", "neondb"} if target_environment == "production" else {_EXPECTED_DATABASES[target_environment]}
    )
    if parsed_url.get_backend_name() != "postgresql" or parsed_url.database not in expected_databases:
        raise MigrationTargetError(
            f"ALEMBIC_TARGET={target_environment} must target database '{_EXPECTED_DATABASES[target_environment]}'."
        )

    expected_database = parsed_url.database or _EXPECTED_DATABASES[target_environment]

    return MigrationTarget(
        environment=target_environment,
        database_url=normalized_url,
        database_name=expected_database,
    )


def verify_migration_connection(connection: Connection, target: MigrationTarget) -> None:
    """Confirm the server-selected database before running any migration operation."""
    actual_database = connection.execute(text("SELECT current_database()")).scalar_one()
    if actual_database != target.database_name:
        raise MigrationTargetError(
            f"ALEMBIC_TARGET={target.environment} connected to an unexpected database."
        )
