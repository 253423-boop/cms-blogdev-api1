from typing import Annotated
import hmac

from fastapi import Depends, Header, Request, Security
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_session
from app.core.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from app.services.auth import AuthenticatedSession, validate_csrf, validate_session
from app.services.errors import OriginError, ServiceCredentialError


DatabaseSession = Annotated[Session, Depends(get_session)]
api2_service_bearer = HTTPBearer(auto_error=False, scheme_name="API2ServiceBearer")
api3_metrics_resolver_bearer = HTTPBearer(auto_error=False, scheme_name="API3MetricsResolverBearer")
admin_session_cookie = APIKeyCookie(
    name=SESSION_COOKIE_NAME,
    auto_error=False,
    scheme_name="AdminSessionCookie",
    description="Cookie de sesion administrativa emitida por POST /auth/login.",
)


def require_allowed_origin(
    origin: Annotated[str | None, Header(alias="Origin", description="Origen administrativo permitido.")] = None,
) -> None:
    if origin is None or origin not in get_settings().allowed_origin_values:
        raise OriginError("ORIGIN_NO_PERMITIDO")


def require_admin_session(
    request: Request,
    database: DatabaseSession,
    session_token: Annotated[str | None, Security(admin_session_cookie)] = None,
) -> AuthenticatedSession:
    if session_token is None:
        from app.services.errors import AuthenticationError

        raise AuthenticationError("SESION_INVALIDA")
    authenticated = validate_session(database, session_token=session_token)
    database.commit()
    request.state.session_cookie_renewal = (authenticated.session_token, authenticated.sesion.vence_en)
    return authenticated


def require_csrf(
    authenticated: Annotated[AuthenticatedSession, Depends(require_admin_session)],
    csrf_token: Annotated[
        str | None,
        Header(alias=CSRF_HEADER_NAME, description="Token CSRF devuelto por POST /auth/login."),
    ] = None,
) -> AuthenticatedSession:
    validate_csrf(authenticated, csrf_token)
    return authenticated


def require_api2_service(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(api2_service_bearer)],
) -> None:
    configured_token = get_settings().api2_service_token
    token = configured_token.get_secret_value() if configured_token is not None else ""
    if credentials is None or not token or not hmac.compare_digest(credentials.credentials, token):
        raise ServiceCredentialError("CREDENCIAL_SERVICIO_INVALIDA")


def require_api3_metrics_resolver(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(api3_metrics_resolver_bearer)],
) -> None:
    configured_token = get_settings().api3_metrics_resolver_token
    token = configured_token.get_secret_value() if configured_token is not None else ""
    if credentials is None or not token or not hmac.compare_digest(credentials.credentials, token):
        raise ServiceCredentialError("CREDENCIAL_SERVICIO_INVALIDA")
