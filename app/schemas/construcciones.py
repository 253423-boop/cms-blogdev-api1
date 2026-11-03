from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer, model_validator


class ConstruccionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision_sitio: int = Field(ge=0, strict=True)


class SolicitudConstruccionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    solicitud_id: UUID
    sitio_id: UUID
    revision_sitio: int
    estado: str
    artefacto_id: str | None
    checksum_artefacto: str | None
    ultimo_error: str | None


class ExportacionRevisionResponse(BaseModel):
    snapshot_publico: dict[str, Any]
    checksum_snapshot: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class AccesoPreviewResponse(BaseModel):
    url_preview: str
    vence_en: datetime

    @field_serializer("vence_en")
    def serialize_expiration(self, value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class ResultadoConstruccionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sitio_id: UUID
    revision_sitio: int = Field(ge=0, strict=True)
    estado: Literal["GENERADA", "FALLIDA"]
    artefacto_id: str | None = None
    checksum_artefacto: Annotated[str | None, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = None
    ultimo_error: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_result_fields(self) -> "ResultadoConstruccionRequest":
        if self.estado == "GENERADA":
            if self.artefacto_id is None or not self.artefacto_id.strip():
                raise ValueError("artefacto_id es obligatorio para una construccion generada.")
            if self.checksum_artefacto is None:
                raise ValueError("checksum_artefacto es obligatorio para una construccion generada.")
            if self.ultimo_error is not None:
                raise ValueError("ultimo_error debe ser null para una construccion generada.")
        else:
            if self.artefacto_id is not None or self.checksum_artefacto is not None:
                raise ValueError("Una construccion fallida no puede incluir datos de artefacto.")
            if self.ultimo_error is not None and not self.ultimo_error.strip():
                raise ValueError("ultimo_error no puede estar vacio.")
        return self
