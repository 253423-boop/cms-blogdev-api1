from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.config import Settings
from app.schemas.construcciones import ResultadoConstruccionRequest
from app.schemas.despliegues import ResultadoDespliegueRequest


class API2DispatchError(RuntimeError):
    error_code = "ENVIO_INCIERTO"


class API2DispatchConfigurationError(API2DispatchError):
    error_code = "CONFIGURACION_API2"


class API2DispatchConflictError(API2DispatchError):
    error_code = "CONFLICTO_IDEMPOTENCIA_API2"


class API2ReconciliationError(API2DispatchError):
    error_code = "RECONCILIACION_INCIERTA"


class _GenerationStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    solicitud_id: UUID
    sitio_id: UUID
    revision_sitio: int = Field(ge=0, strict=True)
    estado: Literal["PENDIENTE", "EN_PROCESO", "GENERADA", "FALLIDA"]
    artefacto_id: str | None = None
    checksum_artefacto: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    ultimo_error: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_terminal_fields(self) -> "_GenerationStatusResponse":
        if self.estado in {"GENERADA", "FALLIDA"}:
            ResultadoConstruccionRequest.model_validate(
                {
                    "sitio_id": self.sitio_id,
                    "revision_sitio": self.revision_sitio,
                    "estado": self.estado,
                    "artefacto_id": self.artefacto_id,
                    "checksum_artefacto": self.checksum_artefacto,
                    "ultimo_error": self.ultimo_error,
                }
            )
        elif self.artefacto_id is not None or self.checksum_artefacto is not None or self.ultimo_error is not None:
            raise ValueError("Una generacion no terminal no puede incluir resultado terminal.")
        return self


class _DeploymentStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orden_id: UUID
    solicitud_id: UUID
    sitio_id: UUID
    revision_sitio: int = Field(ge=0, strict=True)
    artefacto_id: str
    estado: Literal["PENDIENTE", "EN_PROCESO", "DESPLEGADA", "FALLIDA"]
    despliegue_externo_id: str | None = None
    estado_vercel: Literal["READY"] | None = None
    destino_activado: str | None = None
    ultimo_error: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_terminal_fields(self) -> "_DeploymentStatusResponse":
        if not self.artefacto_id.strip():
            raise ValueError("artefacto_id no puede estar vacio.")
        if self.estado in {"DESPLEGADA", "FALLIDA"}:
            ResultadoDespliegueRequest.model_validate(
                {
                    "solicitud_id": self.solicitud_id,
                    "sitio_id": self.sitio_id,
                    "revision_sitio": self.revision_sitio,
                    "artefacto_id": self.artefacto_id,
                    "estado": self.estado,
                    "despliegue_externo_id": self.despliegue_externo_id,
                    "estado_vercel": self.estado_vercel,
                    "destino_activado": self.destino_activado,
                    "ultimo_error": self.ultimo_error,
                }
            )
        elif (
            self.despliegue_externo_id is not None
            or self.estado_vercel is not None
            or self.destino_activado is not None
            or self.ultimo_error is not None
        ):
            raise ValueError("Un despliegue no terminal no puede incluir resultado terminal.")
        return self


@dataclass(frozen=True)
class API2OperationStatus:
    estado: str
    solicitud_id: UUID
    sitio_id: UUID
    revision_sitio: int
    artefacto_id: str | None = None
    checksum_artefacto: str | None = None
    despliegue_externo_id: str | None = None
    orden_id: UUID | None = None
    estado_vercel: str | None = None
    destino_activado: str | None = None
    ultimo_error: str | None = None


class API2DispatchClient:
    """Bounded API 1 to API 2 client for accepting durable Outbox operations."""

    def __init__(self, *, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        if settings.api2_base_url is None or settings.api2_outbound_service_token is None:
            raise API2DispatchConfigurationError("La configuracion de despacho hacia API 2 no esta disponible.")
        self._client = httpx.Client(
            base_url=settings.api2_base_url,
            headers={"Authorization": f"Bearer {settings.api2_outbound_service_token.get_secret_value()}"},
            timeout=httpx.Timeout(settings.outbox_http_timeout_seconds),
            follow_redirects=False,
            transport=transport,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def dispatch_construction(self, payload: Mapping[str, str | int]) -> None:
        self._post("/generaciones", payload)

    def dispatch_deployment(self, payload: Mapping[str, str | int]) -> None:
        self._post("/despliegues", payload)

    def get_generation_status(self, solicitud_id: UUID) -> API2OperationStatus | None:
        payload = self._get_status(f"/generaciones/{solicitud_id}", _GenerationStatusResponse)
        if payload is None:
            return None
        if payload.solicitud_id != solicitud_id:
            raise API2ReconciliationError("API 2 devolvio una generacion distinta.")
        return API2OperationStatus(
            estado=payload.estado,
            solicitud_id=payload.solicitud_id,
            sitio_id=payload.sitio_id,
            revision_sitio=payload.revision_sitio,
            artefacto_id=payload.artefacto_id,
            checksum_artefacto=payload.checksum_artefacto,
            ultimo_error=payload.ultimo_error,
        )

    def get_deployment_status(self, orden_id: UUID) -> API2OperationStatus | None:
        payload = self._get_status(f"/despliegues/{orden_id}", _DeploymentStatusResponse)
        if payload is None:
            return None
        if payload.orden_id != orden_id:
            raise API2ReconciliationError("API 2 devolvio un despliegue distinto.")
        return API2OperationStatus(
            estado=payload.estado,
            orden_id=payload.orden_id,
            solicitud_id=payload.solicitud_id,
            sitio_id=payload.sitio_id,
            revision_sitio=payload.revision_sitio,
            artefacto_id=payload.artefacto_id,
            despliegue_externo_id=payload.despliegue_externo_id,
            estado_vercel=payload.estado_vercel,
            destino_activado=payload.destino_activado,
            ultimo_error=payload.ultimo_error,
        )

    def _post(self, path: str, payload: Mapping[str, str | int]) -> None:
        try:
            response = self._client.post(path, json=payload)
        except httpx.TimeoutException as error:
            raise API2DispatchError("Tiempo de espera al contactar API 2.") from error
        except httpx.RequestError as error:
            raise API2DispatchError("No fue posible contactar API 2.") from error
        if response.status_code in {200, 202}:
            return
        if response.status_code == 409:
            raise API2DispatchConflictError("API 2 reporto un conflicto de idempotencia.")
        raise API2DispatchError("API 2 devolvio una respuesta no aceptada.")

    def _get_status(self, path: str, response_model: type[BaseModel]) -> BaseModel | None:
        try:
            response = self._client.get(path)
        except httpx.TimeoutException as error:
            raise API2ReconciliationError("Tiempo de espera al consultar API 2.") from error
        except httpx.RequestError as error:
            raise API2ReconciliationError("No fue posible consultar API 2.") from error
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise API2ReconciliationError("API 2 devolvio una respuesta de reconciliacion no aceptada.")
        try:
            return response_model.model_validate(response.json())
        except (ValueError, ValidationError) as error:
            raise API2ReconciliationError("API 2 devolvio una respuesta de reconciliacion invalida.") from error
