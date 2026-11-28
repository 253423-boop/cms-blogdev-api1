from contextlib import asynccontextmanager
import logging
import threading
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.routing import Host
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.controllers.actividad import router as actividad_router
from app.controllers.auth import router as auth_router
from app.controllers.construcciones import router as construcciones_router
from app.controllers.despliegues import router as despliegues_router
from app.controllers.editorial import router as editorial_router
from app.controllers.preview import create_preview_app
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.security import CSRF_HEADER_NAME, set_session_cookie
from app.schemas.health import HealthResponse
from app.schemas.errors import RestErrorResponse
from app.workers.outbox import run_worker
from app.services.errors import (
    AuthenticationError,
    ConflictError,
    ConstructionResultConflictError,
    DeploymentResultConflictError,
    CsrfError,
    DeploymentInProgressError,
    DuplicateResourceError,
    EditorialDisabledError,
    InvalidStateError,
    NotFoundError,
    OriginError,
    PublicChangeNotAllowedError,
    RateLimitError,
    ReferencedResourceError,
    ServiceCredentialError,
    StaleRevisionError,
    ValidationError,
)


def _error_response(
    status_code: int,
    codigo: str,
    mensaje: str,
    campos: object | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    detail: dict[str, object] = {"codigo": codigo, "mensaje": mensaje}
    if campos is not None:
        detail["campos"] = campos
    return JSONResponse(status_code=status_code, content={"detail": detail}, headers=headers)


def _validation_fields(error: RequestValidationError) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in error.errors():
        location = item["loc"]
        parts = location[1:] if location and location[0] == "body" else location
        field = ".".join(str(part) for part in parts) or "solicitud"
        message = item["msg"]
        if field not in fields:
            fields[field] = message
        elif message not in fields[field].split("; "):
            fields[field] = f"{fields[field]}; {message}"
    return fields


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    settings = get_settings()
    stop_event = threading.Event()
    worker_thread: threading.Thread | None = None

    if getattr(settings, "run_outbox_worker", True):
        existing_thread = getattr(application.state, "outbox_worker_thread", None)
        if existing_thread is None or not existing_thread.is_alive():
            worker_thread = threading.Thread(
                target=run_worker,
                kwargs={"once": False, "stop_event": stop_event, "settings": settings},
                name="outbox-worker",
                daemon=True,
            )
            worker_thread.start()
            application.state.outbox_worker_thread = worker_thread
            application.state.outbox_stop_event = stop_event
            logger.info("event=outbox_worker_lifespan_started thread=%s", worker_thread.name)

    try:
        yield
    finally:
        active_stop_event = getattr(application.state, "outbox_stop_event", stop_event)
        active_thread = getattr(application.state, "outbox_worker_thread", worker_thread)
        if active_stop_event is not None:
            active_stop_event.set()
        if active_thread is not None and active_thread.is_alive():
            active_thread.join(timeout=5.0)
            logger.info("event=outbox_worker_lifespan_stopped thread=%s", active_thread.name)


def create_app() -> FastAPI:
    """Create the web application without opening external connections."""
    settings = get_settings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="API 1 de gestion de contenidos del CMS BlogDev.",
        lifespan=lifespan,
        responses={
            422: {
                "model": RestErrorResponse,
                "description": "Los datos de la solicitud no son validos.",
            }
        },
    )

    if settings.allowed_origin_values:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.allowed_origin_values),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", CSRF_HEADER_NAME, "Idempotency-Key", "Authorization", "Accept"],
            expose_headers=[CSRF_HEADER_NAME],
        )

    @application.middleware("http")
    async def renew_authenticated_session_cookie(request: Request, call_next):
        response = await call_next(request)
        renewal = getattr(request.state, "session_cookie_renewal", None)
        if renewal is not None and not getattr(request.state, "skip_session_cookie_renewal", False):
            set_session_cookie(response, *renewal)
        return response

    @application.exception_handler(AuthenticationError)
    def authentication_error_handler(_: Request, error: AuthenticationError) -> JSONResponse:
        codigo = "CREDENCIALES_INVALIDAS" if str(error) == "CREDENCIALES_INVALIDAS" else "SESION_INVALIDA"
        return _error_response(401, codigo, "No fue posible autenticar la solicitud.")

    @application.exception_handler(ServiceCredentialError)
    def service_credential_error_handler(_: Request, __: ServiceCredentialError) -> JSONResponse:
        return _error_response(
            401,
            "CREDENCIAL_SERVICIO_INVALIDA",
            "Credencial de servicio invalida.",
            headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
        )

    @application.exception_handler(ConstructionResultConflictError)
    def construction_result_conflict_handler(_: Request, __: ConstructionResultConflictError) -> JSONResponse:
        return _error_response(
            409,
            "ESTADO_INVALIDO",
            "El resultado de construccion es incompatible con el estado actual.",
        )

    @application.exception_handler(DeploymentResultConflictError)
    def deployment_result_conflict_handler(_: Request, __: DeploymentResultConflictError) -> JSONResponse:
        return _error_response(
            409,
            "ESTADO_INVALIDO",
            "El resultado de despliegue es incompatible con el estado actual.",
        )

    @application.exception_handler(StarletteHTTPException)
    def http_exception_handler(_: Request, error: StarletteHTTPException) -> JSONResponse:
        if error.status_code == 404:
            return _error_response(404, "RECURSO_NO_ENCONTRADO", "El recurso solicitado no existe.")
        if error.status_code == 405:
            return _error_response(
                405,
                "METODO_NO_PERMITIDO",
                "El metodo HTTP no esta permitido para este recurso.",
                headers=error.headers,
            )
        return JSONResponse(status_code=error.status_code, content={"detail": error.detail}, headers=error.headers)

    @application.exception_handler(CsrfError)
    def csrf_error_handler(_: Request, __: CsrfError) -> JSONResponse:
        return _error_response(403, "CSRF_INVALIDO", "El token CSRF no es valido.")

    @application.exception_handler(OriginError)
    def origin_error_handler(_: Request, __: OriginError) -> JSONResponse:
        return _error_response(403, "ORIGIN_NO_PERMITIDO", "El origin de la solicitud no esta permitido.")

    @application.exception_handler(RateLimitError)
    def rate_limit_error_handler(_: Request, __: RateLimitError) -> JSONResponse:
        return _error_response(429, "LIMITE_LOGIN_EXCEDIDO", "Demasiados intentos de inicio de sesion.")

    @application.exception_handler(NotFoundError)
    def not_found_error_handler(_: Request, error: NotFoundError) -> JSONResponse:
        return _error_response(404, "RECURSO_NO_ENCONTRADO", str(error))

    @application.exception_handler(DuplicateResourceError)
    def duplicate_error_handler(_: Request, error: DuplicateResourceError) -> JSONResponse:
        return _error_response(409, "RECURSO_DUPLICADO", str(error))

    @application.exception_handler(StaleRevisionError)
    def stale_revision_error_handler(_: Request, error: StaleRevisionError) -> JSONResponse:
        return _error_response(409, "REVISION_OBSOLETA", str(error))

    @application.exception_handler(DeploymentInProgressError)
    def deployment_in_progress_handler(_: Request, error: DeploymentInProgressError) -> JSONResponse:
        return _error_response(409, "DESPLIEGUE_EN_CURSO", str(error))

    @application.exception_handler(EditorialDisabledError)
    def editorial_disabled_handler(_: Request, error: EditorialDisabledError) -> JSONResponse:
        return _error_response(403, "EDICION_DESHABILITADA", str(error))

    @application.exception_handler(InvalidStateError)
    @application.exception_handler(PublicChangeNotAllowedError)
    def invalid_state_handler(_: Request, error: InvalidStateError) -> JSONResponse:
        return _error_response(422, "ESTADO_INVALIDO", str(error))

    @application.exception_handler(ReferencedResourceError)
    def referenced_resource_handler(_: Request, error: ReferencedResourceError) -> JSONResponse:
        return _error_response(409, "ESTADO_INVALIDO", str(error))

    @application.exception_handler(ConflictError)
    def conflict_error_handler(_: Request, error: ConflictError) -> JSONResponse:
        return _error_response(409, "RECURSO_DUPLICADO", str(error))

    @application.exception_handler(ValidationError)
    def validation_error_handler(_: Request, error: ValidationError) -> JSONResponse:
        return _error_response(422, "VALIDACION_INVALIDA", str(error))

    @application.exception_handler(RequestValidationError)
    def request_validation_error_handler(_: Request, error: RequestValidationError) -> JSONResponse:
        return _error_response(
            422,
            "VALIDACION_INVALIDA",
            "Los datos de la solicitud no son validos.",
            _validation_fields(error),
        )

    @application.get(
        "/health",
        response_model=HealthResponse,
        summary="Estado del proceso web",
        tags=["Infraestructura"],
    )
    def health() -> HealthResponse:
        """Report only that the HTTP process is operational."""
        return HealthResponse(status="ok")

    application.include_router(auth_router)
    application.include_router(editorial_router)
    application.include_router(construcciones_router)
    application.include_router(despliegues_router)
    application.include_router(actividad_router)
    if settings.preview_origin is not None:
        preview_host = urlsplit(settings.preview_origin).netloc
        application.router.routes.insert(0, Host(preview_host, app=create_preview_app()))

    return application


app = create_app()
