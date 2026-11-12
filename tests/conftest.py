import os

import pytest
from sqlalchemy.engine import make_url

from app.core.config import Settings, get_settings
from app.core.database import get_engine, get_session_factory
from app.services.auth import login_rate_limiter


initial_settings = Settings()
if initial_settings.database_url is None or initial_settings.test_database_url is None:
    raise RuntimeError("DATABASE_URL y TEST_DATABASE_URL deben estar configuradas para ejecutar pruebas.")
test_database_url = make_url(initial_settings.test_database_url)
if test_database_url.database != "cms_blogdev_test":
    raise RuntimeError("TEST_DATABASE_URL debe apuntar a cms_blogdev_test.")

os.environ["CMS_BLOGDEV_ORIGINAL_DATABASE_URL"] = initial_settings.database_url
os.environ["DATABASE_URL"] = initial_settings.test_database_url
os.environ["APP_ENVIRONMENT"] = "development"
os.environ["COOKIE_SECURE"] = "false"
os.environ["ALLOWED_ORIGINS"] = "https://admin.test"
os.environ.setdefault("RUN_OUTBOX_WORKER", "false")
get_settings.cache_clear()
get_engine.cache_clear()
get_session_factory.cache_clear()


@pytest.fixture(autouse=True)
def reset_login_rate_limiter() -> None:
    login_rate_limiter.reset()
    yield
    login_rate_limiter.reset()
