import pytest
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, text

import app.core.migration_safety as migration_safety
from app.core.migration_safety import MigrationTarget, MigrationTargetError, resolve_migration_target, verify_migration_connection


DEVELOPMENT_URL = "postgresql+psycopg://user:password@localhost:5432/cms_blogdev"
TEST_URL = "postgresql+psycopg://user:password@localhost:5432/cms_blogdev_test"
NEON_URL = "postgresql://user:password@ep-cool-project.us-east-2.aws.neon.tech/neondb?sslmode=require"
RENDER_URL = "postgres://user:password@dpg-server:5432/cms_blogdev"


class _ScalarResult:
    def __init__(self, value: str) -> None:
        self.value = value

    def scalar_one(self) -> str:
        return self.value


class _Connection:
    def __init__(self, database_name: str) -> None:
        self.database_name = database_name
        self.executed = False

    def execute(self, _statement):
        self.executed = True
        return _ScalarResult(self.database_name)


def test_test_target_requires_the_explicit_test_url() -> None:
    target = resolve_migration_target(
        environment="test",
        database_url=DEVELOPMENT_URL,
        test_database_url=TEST_URL,
    )

    assert target.environment == "test"
    assert target.database_name == "cms_blogdev_test"
    assert target.database_url == TEST_URL


@pytest.mark.parametrize("test_database_url", [None, "", "   "])
def test_test_target_rejects_missing_or_empty_test_url(test_database_url: str | None) -> None:
    with pytest.raises(MigrationTargetError, match="TEST_DATABASE_URL"):
        resolve_migration_target(
            environment="test",
            database_url=DEVELOPMENT_URL,
            test_database_url=test_database_url,
        )


def test_test_target_rejects_invalid_test_url() -> None:
    with pytest.raises(MigrationTargetError, match="valid PostgreSQL URL"):
        resolve_migration_target(
            environment="test",
            database_url=DEVELOPMENT_URL,
            test_database_url="not-a-url",
        )


@pytest.mark.parametrize("environment", ["test", "TEST"])
def test_test_target_rejects_development_database(environment: str) -> None:
    with pytest.raises(MigrationTargetError, match="cms_blogdev_test"):
        resolve_migration_target(
            environment=environment,
            database_url=DEVELOPMENT_URL,
            test_database_url=DEVELOPMENT_URL,
        )


def test_unknown_environment_is_rejected_without_a_connection() -> None:
    with pytest.raises(MigrationTargetError, match="ALEMBIC_TARGET"):
        resolve_migration_target(
            environment="staging",
            database_url=DEVELOPMENT_URL,
            test_database_url=TEST_URL,
        )


def test_test_target_never_falls_back_to_development_url() -> None:
    with pytest.raises(MigrationTargetError, match="TEST_DATABASE_URL"):
        resolve_migration_target(
            environment="test",
            database_url=DEVELOPMENT_URL,
            test_database_url=None,
        )


def test_production_target_accepts_cms_blogdev() -> None:
    target = resolve_migration_target(
        environment="production",
        database_url=DEVELOPMENT_URL,
        test_database_url=TEST_URL,
    )

    assert target.environment == "production"
    assert target.database_name == "cms_blogdev"
    assert target.database_url == DEVELOPMENT_URL


def test_production_target_accepts_neondb_and_normalizes_scheme() -> None:
    target = resolve_migration_target(
        environment="production",
        database_url=NEON_URL,
        test_database_url=TEST_URL,
    )

    assert target.environment == "production"
    assert target.database_name == "neondb"
    assert target.database_url.startswith("postgresql+psycopg://")


def test_production_target_normalizes_postgres_scheme() -> None:
    target = resolve_migration_target(
        environment="production",
        database_url=RENDER_URL,
        test_database_url=TEST_URL,
    )

    assert target.environment == "production"
    assert target.database_name == "cms_blogdev"
    assert target.database_url.startswith("postgresql+psycopg://")


def test_production_target_rejects_test_database() -> None:
    with pytest.raises(MigrationTargetError, match="cms_blogdev"):
        resolve_migration_target(
            environment="production",
            database_url=TEST_URL,
            test_database_url=TEST_URL,
        )


@pytest.mark.parametrize("database_url", [None, "", "   "])
def test_production_target_rejects_missing_or_empty_database_url(database_url: str | None) -> None:
    with pytest.raises(MigrationTargetError, match="DATABASE_URL"):
        resolve_migration_target(
            environment="production",
            database_url=database_url,
            test_database_url=TEST_URL,
        )


def test_connection_verification_rejects_an_unexpected_database() -> None:
    target = MigrationTarget(environment="test", database_url=TEST_URL, database_name="cms_blogdev_test")
    connection = _Connection("cms_blogdev")

    with pytest.raises(MigrationTargetError, match="unexpected database"):
        verify_migration_connection(connection, target)  # type: ignore[arg-type]

    assert connection.executed is True


def test_connection_verification_accepts_the_selected_database() -> None:
    target = MigrationTarget(environment="test", database_url=TEST_URL, database_name="cms_blogdev_test")
    connection = _Connection("cms_blogdev_test")

    verify_migration_connection(connection, target)  # type: ignore[arg-type]

    assert connection.executed is True


def test_validation_autobegin_is_closed_before_alembic_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """The validation query must not leave Alembic an external transaction."""
    engine = create_engine("sqlite://")
    target = MigrationTarget(environment="development", database_url=DEVELOPMENT_URL, database_name="cms_blogdev")
    monkeypatch.setattr(migration_safety, "text", lambda _statement: text("SELECT 'cms_blogdev'"))

    with engine.connect() as connection:
        assert connection.in_transaction() is False

        verify_migration_connection(connection, target)
        assert connection.in_transaction() is True

        connection.rollback()
        assert connection.in_transaction() is False

        migration_context = MigrationContext.configure(connection)
        assert migration_context._in_external_transaction is False


@pytest.mark.parametrize("environment", [None, "", "developmental"])
def test_missing_or_invalid_environment_is_rejected_without_a_connection(environment: str | None) -> None:
    with pytest.raises(MigrationTargetError, match="ALEMBIC_TARGET"):
        resolve_migration_target(
            environment=environment,
            database_url=DEVELOPMENT_URL,
            test_database_url=TEST_URL,
        )
