from datetime import date
from typing import Literal
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.integrations.api3_sync import trigger_api3_sync
from app.models import Sitio
from app.repository import editorial as editorial_repository
from app.services.errors import NotFoundError


def list_sites(session: Session, *, solo_activos: bool = True) -> list[Sitio]:
    return editorial_repository.list_sites(session, solo_activos=solo_activos)


def get_site(session: Session, sitio_id: UUID) -> Sitio:
    site = editorial_repository.get_site(session, sitio_id)
    if site is None:
        raise NotFoundError("El sitio no existe.")
    return site


async def synchronize_site_metrics(
    session: Session,
    sitio_id: UUID,
    settings: Settings,
    source: Literal["ga4", "search_console", "all"] = "all",
    start_date: date | None = None,
    end_date: date | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, object]:
    """Verify site existence and trigger API 3 metrics synchronization."""
    site = get_site(session, sitio_id)
    return await trigger_api3_sync(
        settings=settings,
        sitio_id=site.sitio_id,
        source=source,
        start_date=start_date,
        end_date=end_date,
        client=client,
    )
