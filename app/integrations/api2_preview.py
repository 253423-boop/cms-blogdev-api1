from collections.abc import Iterator
from tempfile import SpooledTemporaryFile

import httpx

from app.core.config import Settings


class PreviewUpstreamError(RuntimeError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


_ALLOWED_MEDIA_TYPES = frozenset(
    {
        "text/html",
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/json",
        "image/avif",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/svg+xml",
        "image/webp",
        "font/otf",
        "font/ttf",
        "font/woff",
        "font/woff2",
    }
)


def create_api2_client(**kwargs: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(**kwargs)


def is_allowed_media_type(content_type: str | None) -> bool:
    return content_type is not None and content_type.split(";", 1)[0].strip().lower() in _ALLOWED_MEDIA_TYPES


async def fetch_preview_resource(
    *, settings: Settings, artefacto_id: str, resource_path: str
) -> tuple[SpooledTemporaryFile[bytes], str, int | None]:
    if settings.api2_base_url is None or settings.api2_outbound_service_token is None:
        raise PreviewUpstreamError(503)
    timeout = httpx.Timeout(
        connect=settings.preview_connect_timeout_seconds,
        read=settings.preview_read_timeout_seconds,
        write=settings.preview_read_timeout_seconds,
        pool=settings.preview_connect_timeout_seconds,
    )
    url = f"{settings.api2_base_url}/artefactos/{artefacto_id}/{resource_path}"
    try:
        async with create_api2_client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            async with client.stream(
                "GET",
                url,
                headers={"Authorization": f"Bearer {settings.api2_outbound_service_token.get_secret_value()}"},
            ) as response:
                if response.is_redirect or response.status_code in {401, 403} or response.status_code >= 500:
                    raise PreviewUpstreamError(502)
                if response.status_code == 404:
                    raise PreviewUpstreamError(404)
                if response.status_code != 200:
                    raise PreviewUpstreamError(502)
                content_type = response.headers.get("content-type")
                if not is_allowed_media_type(content_type):
                    raise PreviewUpstreamError(502)
                content_length = response.headers.get("content-length")
                if content_length is not None and (not content_length.isdigit() or int(content_length) > settings.preview_max_resource_bytes):
                    raise PreviewUpstreamError(502)
                file = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > settings.preview_max_resource_bytes:
                        file.close()
                        raise PreviewUpstreamError(502)
                    file.write(chunk)
                file.seek(0)
                return file, content_type, size
    except PreviewUpstreamError:
        raise
    except httpx.TimeoutException as error:
        raise PreviewUpstreamError(504) from error
    except httpx.RequestError as error:
        raise PreviewUpstreamError(503) from error


def file_chunks(file: SpooledTemporaryFile[bytes]) -> Iterator[bytes]:
    try:
        while chunk := file.read(64 * 1024):
            yield chunk
    finally:
        file.close()
