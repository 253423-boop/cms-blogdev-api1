import re
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class LoginRequest(BaseModel):
    email: str
    password: str = Field(min_length=1)

    @field_validator("email")
    @classmethod
    def normalize_and_validate_email(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if not EMAIL_PATTERN.fullmatch(normalized):
            raise ValueError("Correo electronico invalido.")
        return normalized


class AuthResponse(BaseModel):
    usuario_id: UUID
    email: str
    rol: str = "ADMINISTRADOR"
    vence_en: datetime
