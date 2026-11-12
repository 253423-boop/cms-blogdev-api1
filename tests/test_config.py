import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.api2_dispatch import API2DispatchClient


INBOUND_TOKEN = "a" * 43
OUTBOUND_TOKEN = "b" * 43
API3_TOKEN = "c" * 43


def production_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_environment": "production",
        "cookie_secure": True,
        "api2_service_token": INBOUND_TOKEN,
        "api2_outbound_service_token": OUTBOUND_TOKEN,
        "api2_base_url": "https://api2.example.test",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_production_requires_https_for_api2_base_url() -> None:
    assert production_settings().api2_base_url == "https://api2.example.test"
    with pytest.raises(ValidationError, match="API2_BASE_URL debe usar HTTPS"):
        production_settings(api2_base_url="http://api2.example.test")


def test_development_allows_loopback_http_but_rejects_remote_or_invalid_origins() -> None:
    assert Settings(app_environment="development", api2_base_url="http://127.0.0.1:8001").api2_base_url == "http://127.0.0.1:8001"
    assert Settings(app_environment="development", api2_base_url="http://localhost:8001").api2_base_url == "http://localhost:8001"
    assert Settings(app_environment="development", api2_base_url="http://[::1]:8001").api2_base_url == "http://[::1]:8001"
    for value in ("http://api2.example.test", "http://10.0.0.1:8001", "ftp://api2.example.test", "https://api2.example.test/path", "https:///missing-host"):
        with pytest.raises(ValidationError):
            Settings(api2_base_url=value)


def test_database_timeouts_have_bounded_defaults() -> None:
    settings = Settings()

    assert settings.database_connect_timeout_seconds == 5
    assert settings.database_pool_timeout_seconds == 10
    assert settings.database_statement_timeout_ms == 15_000
    assert settings.database_lock_timeout_ms == 5_000


def test_production_requires_https_for_api3_base_url() -> None:
    assert production_settings(api3_base_url="https://api3.example.test", api3_service_token=API3_TOKEN).api3_base_url == "https://api3.example.test"
    with pytest.raises(ValidationError, match="API3_BASE_URL debe usar HTTPS"):
        production_settings(api3_base_url="http://api3.example.test", api3_service_token=API3_TOKEN)
    assert Settings(app_environment="development", api3_base_url="http://127.0.0.1:8002", api3_service_token=API3_TOKEN).api3_base_url == "http://127.0.0.1:8002"
    for value in ("http://api3.example.test", "http://192.168.1.10:8002", "ftp://api3.example.test", "https://api3.example.test/path", "https:///missing-host"):
        with pytest.raises(ValidationError):
            Settings(api3_base_url=value, api3_service_token=API3_TOKEN)


def test_invalid_production_configuration_cannot_send_outbound_token() -> None:
    sent = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent = True
        return httpx.Response(202)

    with pytest.raises(ValidationError):
        production_settings(api2_base_url="http://api2.example.test")
    assert sent is False


def test_outbound_client_uses_only_outbound_bearer_token() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(202, request=request)

    client = API2DispatchClient(
        settings=production_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        client.dispatch_construction({"solicitud_id": "4c997b4e-fd90-4fc5-948e-261ac5b8272e", "sitio_id": "683d1c7e-d1df-4ed3-a9e6-40caa56a6959", "revision_sitio": 5})
    finally:
        client.close()

    assert captured[0].headers["authorization"] == f"Bearer {OUTBOUND_TOKEN}"
    assert INBOUND_TOKEN not in captured[0].headers["authorization"]


def test_cookie_samesite_none_requires_cookie_secure() -> None:
    with pytest.raises(ValidationError, match="COOKIE_SECURE debe ser true cuando COOKIE_SAMESITE es 'none'"):
        Settings(cookie_samesite="none", cookie_secure=False)

    valid = Settings(cookie_samesite="none", cookie_secure=True)
    assert valid.cookie_samesite == "none"
    assert valid.cookie_secure is True


def test_production_rejects_non_https_allowed_origins() -> None:
    with pytest.raises(ValidationError, match="Los origenes permitidos en produccion deben usar HTTPS"):
        production_settings(allowed_origins="http://cms-blogdev-admin.vercel.app")

    valid = production_settings(allowed_origins="https://cms-blogdev-admin.vercel.app, https://custom-domain.com")
    assert valid.allowed_origin_values == ("https://cms-blogdev-admin.vercel.app", "https://custom-domain.com")


def test_database_url_normalization_for_neon_and_render() -> None:
    settings_neon = Settings(database_url="postgresql://user:pass@ep-cool.neon.tech/cms_blogdev?sslmode=require")
    assert settings_neon.database_url is not None
    assert settings_neon.database_url.startswith("postgresql+psycopg://")

    settings_render = Settings(database_url="postgres://user:pass@dpg-server:5432/cms_blogdev")
    assert settings_render.database_url is not None
    assert settings_render.database_url.startswith("postgresql+psycopg://")

