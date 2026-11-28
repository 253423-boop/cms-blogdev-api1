from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _ResponseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SitioResponse(_ResponseSchema):
    sitio_id: UUID
    slug: str
    nombre: str
    url_publica: str | None
    editorial_habilitado: bool
    revision_actual: int
    activo: bool = True


class SitioListResponse(_Schema):
    items: list[SitioResponse]


class CategoriaResponse(_ResponseSchema):
    categoria_id: UUID
    sitio_id: UUID
    nombre: str
    slug: str
    descripcion: str | None
    revision_categoria: int


class CategoriaListResponse(_Schema):
    items: list[CategoriaResponse]


class CategoriaCreateRequest(_Schema):
    sitio_id: UUID
    nombre: str
    slug: str
    descripcion: str | None = None


class CategoriaUpdateRequest(_Schema):
    revision_esperada: int = Field(ge=1)
    nombre: str = None
    slug: str = None
    descripcion: str | None = None


class CategoriaMutationResponse(_Schema):
    categoria: CategoriaResponse
    revision_sitio: int


class PublicacionResponse(_ResponseSchema):
    publicacion_id: UUID
    sitio_id: UUID
    titulo: str | None
    slug: str | None
    contenido: str | None
    imagen_portada: str | None = None
    estado: str
    categoria_id: UUID | None
    plantilla_id: UUID
    revision_publicacion: int
    creada_en: datetime
    actualizada_en: datetime


class PublicacionListResponse(_Schema):
    items: list[PublicacionResponse]


class PublicacionCreateRequest(_Schema):
    sitio_id: UUID
    titulo: str | None = None
    slug: str | None = None
    contenido: str | None = None
    imagen_portada: str | None = None
    categoria_id: UUID | None = None


class PublicacionUpdateRequest(_Schema):
    revision_esperada: int = Field(ge=1)
    titulo: str | None = None
    slug: str | None = None
    contenido: str | None = None
    imagen_portada: str | None = None
    categoria_id: UUID | None = None


class RevisionEsperadaRequest(_Schema):
    revision_esperada: int = Field(ge=1)


class PublicacionMutationResponse(_Schema):
    publicacion: PublicacionResponse
    revision_sitio: int
    solicitud_construccion_id: UUID | None = None


class PlantillaResponse(_ResponseSchema):
    plantilla_id: UUID
    nombre: str
    estructura: dict[str, Any]
    revision_plantilla: int


class PlantillaTemaRequest(_Schema):
    color_principal: Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]
    ancho_contenido_px: int = Field(ge=600, le=1000, strict=True)


class PlantillaEstructuraRequest(_Schema):
    secciones: list[Literal["titulo", "contenido"]]
    tema: PlantillaTemaRequest

    @model_validator(mode="after")
    def require_standard_sections(self) -> "PlantillaEstructuraRequest":
        if self.secciones != ["titulo", "contenido"]:
            raise ValueError("secciones debe ser exactamente [titulo, contenido].")
        return self


class PlantillaUpdateRequest(_Schema):
    revision_esperada: int = Field(ge=1)
    estructura: PlantillaEstructuraRequest


class RevisionSitioAfectadaResponse(_Schema):
    sitio_id: UUID
    revision_sitio: int


class PlantillaMutationResponse(_Schema):
    plantilla: PlantillaResponse
    revisiones_sitio_afectadas: list[RevisionSitioAfectadaResponse]


class SincronizarMetricasRequest(_Schema):
    source: Literal["ga4", "search_console", "all"] = "all"
    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def validate_dates(self) -> "SincronizarMetricasRequest":
        if (self.start_date is None) != (self.end_date is None):
            raise ValueError("Debe indicar ambos extremos de fecha o ninguno.")
        if self.start_date is not None and self.end_date is not None:
            if self.end_date < self.start_date:
                raise ValueError("end_date debe ser posterior o igual a start_date.")
        return self


class SincronizarMetricasResponse(_Schema):
    site_id: str
    start_date: date
    end_date: date
    total_records: int
    details: list[dict[str, Any]]
