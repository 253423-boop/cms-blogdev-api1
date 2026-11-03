from typing import Any

from pydantic import BaseModel


class ErrorDetail(BaseModel):
    """Standard REST error detail defined by the API 1 specification."""

    codigo: str
    mensaje: str
    campos: dict[str, Any] | None = None


class ErrorResponse(BaseModel):
    """Standard REST error envelope defined by the API 1 specification."""

    detail: ErrorDetail


class ImmutableRecordError(RuntimeError):
    """Raised when application code attempts to mutate an immutable record."""
