from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from urllib.parse import urlsplit


class ResolverUrlsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sitio_id: UUID
    urls: list[str] = Field(min_length=1, max_length=250)

    @field_validator("urls")
    @classmethod
    def validate_urls(cls, urls: list[str]) -> list[str]:
        for value in urls:
            parsed = urlsplit(value)
            if len(value) > 2048 or parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("Cada URL debe usar HTTP(S) y tener como maximo 2048 caracteres.")
        return urls


class UrlResolution(BaseModel):
    url: str
    publicacion_id: UUID | None


class ResolverUrlsResponse(BaseModel):
    sitio_id: UUID
    resoluciones: list[UrlResolution]
