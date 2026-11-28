from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _ResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ActividadItem(_ResponseSchema):
    """Representación pública de un registro de actividad administrativa."""

    actividad_id: UUID
    sitio_id: UUID | None = None
    sitio_nombre: str | None = None
    usuario_id: UUID | None = None
    usuario_email: str | None = None
    tipo_accion: str
    modulo: str
    recurso_id: str | None = None
    recurso_nombre: str | None = None
    estado_resultado: str
    metadatos: dict[str, Any] = Field(default_factory=dict)
    creado_en: datetime


class ActividadListResponse(_Schema):
    """Lista paginada de eventos de auditoría."""

    items: list[ActividadItem]
    total: int
    limit: int
    offset: int
