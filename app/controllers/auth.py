import logging
from time import perf_counter

from fastapi import APIRouter, Depends, Request, Response, status

from app.controllers.dependencies import DatabaseSession, require_admin_session, require_allowed_origin, require_csrf
from app.core.config import get_settings
from app.core.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME, set_session_cookie
from app.schemas.auth import AuthResponse, LoginRequest
from app.services.auth import AuthenticatedSession, login, logout


router = APIRouter(prefix="/auth", tags=["Autenticacion"])
logger = logging.getLogger(__name__)


@router.post(
    "/login",
    response_model=AuthResponse,
    status_code=status.HTTP_200_OK,
    responses={401: {"description": "Credenciales invalidas"}, 429: {"description": "Limite excedido"}},
)
def login_endpoint(
    payload: LoginRequest,
    request: Request,
    response: Response,
    database: DatabaseSession,
    _: None = Depends(require_allowed_origin),
) -> AuthResponse:
    client_ip = request.client.host if request.client else "unknown"
    result = login(database, email=payload.email, password=payload.password, ip_address=client_ip)
    started_at = perf_counter()
    try:
        database.commit()
    except Exception as error:
        logger.info(
            "event=auth_login_database_commit duration_ms=%.1f outcome=error error_type=%s",
            (perf_counter() - started_at) * 1000,
            type(error).__name__,
        )
        raise
    logger.info("event=auth_login_database_commit duration_ms=%.1f outcome=ok", (perf_counter() - started_at) * 1000)
    set_session_cookie(response, result.session_token, result.sesion.vence_en)
    response.headers[CSRF_HEADER_NAME] = result.csrf_token
    return AuthResponse(
        usuario_id=result.usuario.usuario_id,
        email=result.usuario.email,
        vence_en=result.sesion.vence_en,
    )


@router.get("/me", response_model=AuthResponse, status_code=status.HTTP_200_OK)
def me_endpoint(
    authenticated: AuthenticatedSession = Depends(require_admin_session),
) -> AuthResponse:
    return AuthResponse(
        usuario_id=authenticated.usuario.usuario_id,
        email=authenticated.usuario.email,
        vence_en=authenticated.sesion.vence_en,
    )


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_allowed_origin)],
)
def logout_endpoint(
    request: Request,
    response: Response,
    database: DatabaseSession,
    authenticated: AuthenticatedSession = Depends(require_csrf),
) -> Response:
    logout(database, authenticated)
    database.commit()
    request.state.skip_session_cookie_renewal = True
    settings = get_settings()
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
    )
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
