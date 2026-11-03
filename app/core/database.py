from collections.abc import Generator
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings
from app.services.errors import DuplicateResourceError, ReferencedResourceError


_DUPLICATE_CONSTRAINTS = frozenset(
    {
        "uq_categorias_sitio_nombre_normalizado",
        "uq_categorias_sitio_slug",
        "uq_publicaciones_sitio_slug",
    }
)
_CATEGORY_REFERENCE_CONSTRAINT = "fk_publicaciones_categoria_mismo_sitio"


class Base(DeclarativeBase):
    """Base metadata registry for the future CMS entities."""


class DatabaseConfigurationError(RuntimeError):
    """Raised when a database operation is requested without a configured URL."""


class DatabaseConnectionError(RuntimeError):
    """Raised when PostgreSQL cannot be reached."""


@lru_cache
def get_engine() -> Engine:
    """Create the SQLAlchemy engine lazily, avoiding connections during import."""
    settings = get_settings()
    database_url = settings.database_url
    if database_url is None:
        raise DatabaseConfigurationError("DATABASE_URL is not configured.")
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_timeout=settings.database_pool_timeout_seconds,
        connect_args={
            "connect_timeout": settings.database_connect_timeout_seconds,
            "options": (
                f"-c statement_timeout={settings.database_statement_timeout_ms} "
                f"-c lock_timeout={settings.database_lock_timeout_ms}"
            ),
        },
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    """Build the session factory used by FastAPI dependencies and workers."""
    return sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)


def get_session() -> Generator[Session, None, None]:
    """Yield one session and always close it after the request completes."""
    session = get_session_factory()()
    try:
        yield session
    except IntegrityError as error:
        session.rollback()
        constraint_name = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if constraint_name in _DUPLICATE_CONSTRAINTS:
            raise DuplicateResourceError("Ya existe un recurso con esos datos.") from error
        if constraint_name == _CATEGORY_REFERENCE_CONSTRAINT:
            raise ReferencedResourceError(
                "No se puede eliminar una categoria referenciada por publicaciones."
            ) from error
        raise
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_database_connection() -> None:
    """Perform an explicit, non-destructive PostgreSQL connectivity check."""
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
    except DatabaseConfigurationError:
        raise
    except Exception as error:
        raise DatabaseConnectionError("Unable to connect to PostgreSQL.") from error
