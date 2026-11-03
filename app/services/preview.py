import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import SolicitudConstruccion
from app.repository import editorial as editorial_repository
from app.services.errors import InvalidStateError, NotFoundError


class PreviewConfigurationError(RuntimeError):
    pass


class PreviewTokenError(ValueError):
    pass


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    if not value or not all(character.isalnum() or character in "-_" for character in value):
        raise PreviewTokenError("Formato de token invalido.")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception as error:
        raise PreviewTokenError("Formato de token invalido.") from error


def require_preview_configuration(settings: Settings) -> None:
    if (
        settings.api2_base_url is None
        or settings.api2_outbound_service_token is None
        or settings.preview_origin is None
        or settings.preview_token_secret is None
    ):
        raise PreviewConfigurationError("La previsualizacion no esta configurada.")


def create_preview_token(
    *, solicitud_id: UUID, artefacto_id: str, now: datetime, settings: Settings
) -> tuple[str, datetime]:
    require_preview_configuration(settings)
    if not artefacto_id.strip():
        raise ValueError("El artefacto no puede estar vacio.")
    issued_at = int(now.astimezone(timezone.utc).timestamp())
    expires_at = issued_at + settings.preview_token_ttl_seconds
    payload = {
        "v": 1,
        "sid": str(solicitud_id),
        "aid": artefacto_id,
        "iat": issued_at,
        "exp": expires_at,
    }
    encoded_payload = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    secret = settings.preview_token_secret.get_secret_value().encode("utf-8")
    signature = _b64encode(hmac.new(secret, encoded_payload.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded_payload}.{signature}", datetime.fromtimestamp(expires_at, timezone.utc)


def decode_preview_token(*, token: str, now: datetime, settings: Settings) -> dict[str, object]:
    require_preview_configuration(settings)
    parts = token.split(".")
    if len(parts) != 2:
        raise PreviewTokenError("Formato de token invalido.")
    encoded_payload, encoded_signature = parts
    secret = settings.preview_token_secret.get_secret_value().encode("utf-8")
    expected = _b64encode(hmac.new(secret, encoded_payload.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(encoded_signature, expected):
        raise PreviewTokenError("Firma de token invalida.")
    try:
        payload = json.loads(_b64decode(encoded_payload))
    except (TypeError, json.JSONDecodeError) as error:
        raise PreviewTokenError("Payload de token invalido.") from error
    if not isinstance(payload, dict) or set(payload) != {"v", "sid", "aid", "iat", "exp"}:
        raise PreviewTokenError("Payload de token invalido.")
    if payload["v"] != 1 or not isinstance(payload["sid"], str) or not isinstance(payload["aid"], str):
        raise PreviewTokenError("Payload de token invalido.")
    if (
        isinstance(payload["iat"], bool)
        or isinstance(payload["exp"], bool)
        or not isinstance(payload["iat"], int)
        or not isinstance(payload["exp"], int)
        or payload["exp"] <= payload["iat"]
    ):
        raise PreviewTokenError("Payload de token invalido.")
    try:
        UUID(payload["sid"])
    except ValueError as error:
        raise PreviewTokenError("Payload de token invalido.") from error
    if not payload["aid"].strip() or payload["exp"] <= int(now.astimezone(timezone.utc).timestamp()):
        raise PreviewTokenError("Token vencido o invalido.")
    return payload


def validate_preview_construction(
    session: Session, *, solicitud_id: UUID, artefacto_id: str
) -> SolicitudConstruccion:
    construction = editorial_repository.get_construction(session, solicitud_id)
    if construction is None:
        raise NotFoundError("La solicitud de construccion no existe.")
    if (
        construction.estado != "GENERADA"
        or construction.artefacto_id != artefacto_id
        or not construction.artefacto_id
        or construction.checksum_artefacto is None
        or not re.fullmatch(r"[0-9a-f]{64}", construction.checksum_artefacto)
    ):
        raise InvalidStateError("La construccion no tiene un artefacto disponible para previsualizacion.")
    return construction


def get_previewable_construction(session: Session, *, solicitud_id: UUID) -> SolicitudConstruccion:
    construction = editorial_repository.get_construction(session, solicitud_id)
    if construction is None:
        raise NotFoundError("La solicitud de construccion no existe.")
    return validate_preview_construction(
        session, solicitud_id=solicitud_id, artefacto_id=construction.artefacto_id or ""
    )
