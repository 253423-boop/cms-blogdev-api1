from pydantic import BaseModel


class RestErrorDetail(BaseModel):
    codigo: str
    mensaje: str
    campos: dict[str, str] | None = None


class RestErrorResponse(BaseModel):
    detail: RestErrorDetail
