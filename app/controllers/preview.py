from datetime import datetime, timezone
from pathlib import PurePosixPath
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse

from app.controllers.dependencies import DatabaseSession
from app.core.config import get_settings
from app.integrations.api2_preview import PreviewUpstreamError, fetch_preview_resource, file_chunks
from app.services.errors import InvalidStateError, NotFoundError
from app.services.preview import PreviewConfigurationError, PreviewTokenError, decode_preview_token, validate_preview_construction


PREVIEW_COOKIE_NAME = "cms_blogdev_preview"


def _security_headers() -> dict[str, str]:
    settings = get_settings()
    headers = {
        "Cache-Control": "no-store, private",
        "Pragma": "no-cache",
        "X-Robots-Tag": "noindex, nofollow, noarchive",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; base-uri 'none'; object-src 'none'; connect-src 'none'; img-src 'self' data:; font-src 'self'; script-src 'self'; style-src 'self';"
    }
    if settings.allowed_origin_values:
        headers["Content-Security-Policy"] += f" frame-ancestors {' '.join(settings.allowed_origin_values)};"
    return headers


def _not_found() -> Response:
    return Response(status_code=404, headers=_security_headers())


def _resource_path(path: str, request: Request) -> str | None:
    raw_path = request.scope.get("raw_path", b"")
    if b"%" in raw_path or "\\" in path or "\x00" in path or path.startswith("/"):
        return None
    if not path:
        return "index.html"
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts[:-1]) or any(part in {".", ".."} for part in parts):
        return None
    if ":" in parts[0] or "//" in path:
        return None
    normalized = str(PurePosixPath(path))
    if normalized != path.rstrip("/"):
        return None
    return f"{path}index.html" if path.endswith("/") else path


def _validated_token(request: Request, database: DatabaseSession) -> tuple[UUID, str] | None:
    token = request.cookies.get(PREVIEW_COOKIE_NAME)
    if token is None:
        return None
    try:
        payload = decode_preview_token(token=token, now=datetime.now(timezone.utc), settings=get_settings())
        solicitud_id = UUID(str(payload["sid"]))
        artefacto_id = str(payload["aid"])
        validate_preview_construction(database, solicitud_id=solicitud_id, artefacto_id=artefacto_id)
        return solicitud_id, artefacto_id
    except (PreviewConfigurationError, PreviewTokenError, ValueError, NotFoundError, InvalidStateError):
        return None


router = APIRouter(include_in_schema=False)


@router.get("/acceso/{token}")
def access_preview(token: str, database: DatabaseSession) -> Response:
    try:
        payload = decode_preview_token(token=token, now=datetime.now(timezone.utc), settings=get_settings())
        validate_preview_construction(
            database, solicitud_id=UUID(str(payload["sid"])), artefacto_id=str(payload["aid"])
        )
    except (PreviewConfigurationError, PreviewTokenError, ValueError, NotFoundError, InvalidStateError):
        return _not_found()
    response = RedirectResponse(url="/", status_code=303, headers=_security_headers())
    seconds_remaining = max(0, int(payload["exp"]) - int(datetime.now(timezone.utc).timestamp()))
    response.set_cookie(
        PREVIEW_COOKIE_NAME,
        token,
        max_age=seconds_remaining,
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
        path="/",
    )
    return response


@router.get("/{resource_path:path}")
async def preview_resource(resource_path: str, request: Request, database: DatabaseSession) -> Response:
    authorization = _validated_token(request, database)
    normalized_path = _resource_path(resource_path, request)
    if authorization is None or normalized_path is None:
        return _not_found()
    _, artefacto_id = authorization
    try:
        file, content_type, content_length = await fetch_preview_resource(
            settings=get_settings(),
            artefacto_id=quote(artefacto_id, safe=""),
            resource_path="/".join(quote(segment, safe="") for segment in normalized_path.split("/")),
        )
    except PreviewUpstreamError as error:
        if error.status_code == 404:
            return _not_found()
        status_code = error.status_code if error.status_code in {503, 504} else 502
        return Response(status_code=status_code, headers=_security_headers())
    headers = _security_headers()
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    return StreamingResponse(file_chunks(file), media_type=content_type, headers=headers)


def create_preview_app() -> FastAPI:
    application = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    application.include_router(router)
    return application
