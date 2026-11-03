from typing import Annotated, Literal
from uuid import UUID

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, UrlConstraints, model_validator


HttpsUrl = Annotated[AnyHttpUrl, UrlConstraints(allowed_schemes=["https"])]


class OrdenDespliegueCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    solicitud_id: UUID
    revision_sitio: int = Field(ge=0, strict=True)


class OrdenDespliegueResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    orden_id: UUID
    solicitud_id: UUID
    sitio_id: UUID
    revision_sitio: int
    estado: str
    despliegue_externo_id: str | None
    ultimo_error: str | None


class AutorizacionDespliegueResponse(BaseModel):
    orden_id: UUID
    sitio_id: UUID
    revision_sitio: int
    artefacto_id: str | None
    autorizado: bool


class ResultadoDespliegueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    solicitud_id: UUID
    sitio_id: UUID
    revision_sitio: int = Field(ge=0, strict=True)
    artefacto_id: str
    estado: Literal["DESPLEGADA", "FALLIDA"]
    despliegue_externo_id: str | None = None
    estado_vercel: Literal["READY"] | None = None
    destino_activado: HttpsUrl | None = None
    ultimo_error: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_result_fields(self) -> "ResultadoDespliegueRequest":
        if not self.artefacto_id.strip():
            raise ValueError("artefacto_id no puede estar vacio.")
        if self.estado == "DESPLEGADA":
            if self.despliegue_externo_id is None or not self.despliegue_externo_id.strip():
                raise ValueError("despliegue_externo_id es obligatorio para un despliegue exitoso.")
            if self.estado_vercel != "READY" or self.destino_activado is None:
                raise ValueError("Un despliegue exitoso requiere evidencia de Vercel lista y activada.")
            if self.ultimo_error is not None:
                raise ValueError("ultimo_error debe ser null para un despliegue exitoso.")
        else:
            if self.despliegue_externo_id is not None:
                raise ValueError("Un despliegue fallido no puede incluir identificador externo.")
            if self.estado_vercel is not None or self.destino_activado is not None:
                raise ValueError("Un despliegue fallido no puede incluir evidencia de activacion.")
            if self.ultimo_error is not None and not self.ultimo_error.strip():
                raise ValueError("ultimo_error no puede estar vacio.")
        return self
