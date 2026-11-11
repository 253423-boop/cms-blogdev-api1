"""Asynchronous HTTP integration for triggering API 3 metric synchronization."""

from datetime import date
from typing import Literal
from uuid import UUID

import httpx

from app.core.config import Settings


class API3SyncError(RuntimeError):
    """Base exception for API 3 synchronization failures."""

    def __init__(self, status_code: int, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.status_code = status_code
        self.codigo = codigo
        self.mensaje = mensaje


class API3SyncConflictError(API3SyncError):
    """Raised when another sync process holds the lock for this site/range."""

    def __init__(self, mensaje: str = "Ya existe una sincronizacion en curso para este sitio.") -> None:
        super().__init__(409, "SINCRONIZACION_EN_CURSO", mensaje)


class API3SyncConfigurationError(API3SyncError):
    """Raised when API 3 reports sync is disabled or site is misconfigured."""

    def __init__(self, mensaje: str = "La sincronizacion no esta habilitada o el sitio no esta configurado.") -> None:
        super().__init__(400, "CONFIGURACION_INVALIDA", mensaje)


class API3SyncUnavailableError(API3SyncError):
    """Raised when API 3 is unreachable or returns a server error."""

    def __init__(self, mensaje: str = "El servicio de analitica no esta disponible.") -> None:
        super().__init__(503, "SERVICIO_METRICAS_NO_DISPONIBLE", mensaje)


async def trigger_api3_sync(
    *,
    settings: Settings,
    sitio_id: UUID,
    source: Literal["ga4", "search_console", "all"] = "all",
    start_date: date | None = None,
    end_date: date | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, object]:
    """Invoke POST /api/sync on API 3 with service authentication."""

    if settings.api3_base_url is None or settings.api3_service_token is None:
        raise API3SyncUnavailableError("API 3 no esta configurada en API 1.")

    payload: dict[str, object] = {
        "site_id": str(sitio_id),
        "source": source,
    }
    if start_date is not None:
        payload["start_date"] = start_date.isoformat()
    if end_date is not None:
        payload["end_date"] = end_date.isoformat()

    headers = {
        "Authorization": f"Bearer {settings.api3_service_token.get_secret_value()}",
        "Content-Type": "application/json",
    }

    url = f"{settings.api3_base_url.rstrip('/')}/api/sync"

    async def _dispatch(http_client: httpx.AsyncClient) -> httpx.Response:
        return await http_client.post(
            url,
            json=payload,
            headers=headers,
            timeout=settings.api3_http_timeout_seconds,
        )

    try:
        if client is not None:
            response = await _dispatch(client)
        else:
            async with httpx.AsyncClient(
                timeout=settings.api3_http_timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as async_client:
                response = await _dispatch(async_client)
    except httpx.TimeoutException as exc:
        raise API3SyncUnavailableError("Tiempo de espera agotado al conectar con API 3.") from exc
    except httpx.RequestError as exc:
        raise API3SyncUnavailableError("No fue posible conectar con el servicio de analitica.") from exc

    if response.status_code == 200:
        try:
            return response.json()
        except Exception as exc:
            raise API3SyncUnavailableError("Respuesta no parseable de API 3.") from exc

    content_type = response.headers.get("content-type", "")
    error_detail = ""
    if "application/json" in content_type:
        try:
            body = response.json()
            error_detail = str(body.get("detail", ""))
        except Exception:
            pass

    if response.status_code == 409:
        raise API3SyncConflictError(error_detail or "Ya existe una sincronizacion en curso para este sitio.")
    if response.status_code in {400, 422}:
        raise API3SyncConfigurationError(error_detail or "La solicitud de sincronizacion es invalida.")
    if response.status_code in {401, 403}:
        raise API3SyncUnavailableError("Credencial de servicio rechazada por API 3.")
    if response.status_code >= 500:
        raise API3SyncUnavailableError("El servicio de analitica devolvio un error interno.")

    raise API3SyncUnavailableError(f"Respuesta inesperada de API 3: {response.status_code}")
