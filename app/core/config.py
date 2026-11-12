from functools import lru_cache
import ipaddress
import re
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_environment: str = "development"
    app_name: str = "CMS BlogDev API 1"
    app_version: str = "0.1.0"
    log_level: str = "INFO"
    database_url: str | None = None
    test_database_url: str | None = None
    database_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    database_pool_timeout_seconds: int = Field(default=10, ge=1, le=60)
    database_statement_timeout_ms: int = Field(default=15_000, ge=1_000, le=120_000)
    database_lock_timeout_ms: int = Field(default=5_000, ge=1_000, le=60_000)
    initial_admin_email: str | None = None
    initial_admin_password: str | None = None
    allowed_origins: str = ""
    cookie_secure: bool = True
    cookie_samesite: str = "lax"
    api2_service_token: SecretStr | None = None
    api2_base_url: str | None = None
    api2_outbound_service_token: SecretStr | None = None
    api3_base_url: str | None = None
    api3_service_token: SecretStr | None = None
    api3_metrics_resolver_token: SecretStr | None = None
    api3_http_timeout_seconds: float = Field(default=10, gt=0, le=60)
    preview_origin: str | None = None
    preview_token_secret: SecretStr | None = None
    preview_token_ttl_seconds: int = Field(default=900, ge=1, le=3600)
    preview_connect_timeout_seconds: float = Field(default=5, gt=0, le=60)
    preview_read_timeout_seconds: float = Field(default=15, gt=0, le=120)
    preview_max_resource_bytes: int = Field(default=20 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    outbox_lease_seconds: int = Field(default=60, ge=1, le=3600)
    outbox_batch_size: int = Field(default=25, ge=1, le=1000)
    outbox_http_timeout_seconds: float = Field(default=10, gt=0, le=60)
    outbox_poll_interval_seconds: float = Field(default=1, gt=0, le=60)
    outbox_max_attempts: int = Field(default=8, ge=1, le=100)
    outbox_retry_base_seconds: int = Field(default=2, ge=1, le=3600)
    outbox_retry_max_seconds: int = Field(default=900, ge=1, le=86400)
    run_outbox_worker: bool = True

    @field_validator("database_url", "test_database_url", mode="before")
    @classmethod
    def empty_database_url_is_unconfigured(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            if stripped.startswith("postgres://"):
                return "postgresql+psycopg://" + stripped[len("postgres://"):]
            if stripped.startswith("postgresql://") and not stripped.startswith("postgresql+"):
                return "postgresql+psycopg://" + stripped[len("postgresql://"):]
            return stripped
        return value

    @field_validator("api2_service_token", mode="before")
    @classmethod
    def validate_api2_service_token(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,}", value):
            raise ValueError("API2_SERVICE_TOKEN debe ser un token opaco Base64URL de al menos 256 bits.")
        return value

    @field_validator("api2_outbound_service_token", "api3_service_token", "api3_metrics_resolver_token", "preview_token_secret", mode="before")
    @classmethod
    def validate_preview_secret(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,}", value):
            raise ValueError("Los secretos de preview deben ser tokens opacos Base64URL de al menos 256 bits.")
        return value

    @field_validator("api2_base_url", "api3_base_url", "preview_origin")
    @classmethod
    def validate_http_origin(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("Las URL de preview deben ser origenes HTTP(S) sin ruta, consulta ni fragmento.")
        if parsed.scheme == "http" and str(info.data.get("app_environment", "development")).casefold() != "production":
            try:
                is_loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
            except ValueError:
                is_loopback = parsed.hostname == "localhost"
            if not is_loopback:
                raise ValueError("Las URL HTTP solo se permiten para destinos loopback locales.")
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_cookie_security(self) -> "Settings":
        if self.app_environment.casefold() == "production" and not self.cookie_secure:
            raise ValueError("COOKIE_SECURE debe ser true en produccion.")
        if self.app_environment.casefold() == "production" and self.api2_service_token is None:
            raise ValueError("API2_SERVICE_TOKEN debe estar configurado en produccion.")
        if self.cookie_samesite not in {"lax", "strict", "none"}:
            raise ValueError("COOKIE_SAMESITE debe ser lax, strict o none.")
        if self.cookie_samesite == "none" and not self.cookie_secure:
            raise ValueError("COOKIE_SECURE debe ser true cuando COOKIE_SAMESITE es 'none'.")
        if self.app_environment.casefold() == "production":
            for origin in self.allowed_origin_values:
                if urlsplit(origin).scheme != "https":
                    raise ValueError("Los origenes permitidos en produccion deben usar HTTPS.")
        if self.preview_origin is not None and self.preview_origin in self.allowed_origin_values:
            raise ValueError("PREVIEW_ORIGIN debe ser distinto de los origenes administrativos.")
        if self.app_environment.casefold() == "production" and self.preview_origin is not None:
            if urlsplit(self.preview_origin).scheme != "https":
                raise ValueError("PREVIEW_ORIGIN debe usar HTTPS en produccion.")
        if self.app_environment.casefold() == "production":
            for setting_name, origin in (("API2_BASE_URL", self.api2_base_url), ("API3_BASE_URL", self.api3_base_url)):
                if origin is not None and urlsplit(origin).scheme != "https":
                    raise ValueError(f"{setting_name} debe usar HTTPS en produccion.")
        if self.outbox_retry_max_seconds < self.outbox_retry_base_seconds:
            raise ValueError("OUTBOX_RETRY_MAX_SECONDS no puede ser menor que OUTBOX_RETRY_BASE_SECONDS.")
        if self.outbox_lease_seconds <= self.outbox_http_timeout_seconds:
            raise ValueError("OUTBOX_LEASE_SECONDS debe superar OUTBOX_HTTP_TIMEOUT_SECONDS.")
        return self

    @property
    def allowed_origin_values(self) -> tuple[str, ...]:
        return tuple(origin.strip() for origin in self.allowed_origins.split(",") if origin.strip())


@lru_cache
def get_settings() -> Settings:
    """Return cached process configuration."""
    return Settings()
