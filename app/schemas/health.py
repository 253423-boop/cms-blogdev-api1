from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Response for process liveness only."""

    status: str
