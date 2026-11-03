from datetime import date, datetime
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import Settings


class API3MetricsError(RuntimeError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class DailyMetric(BaseModel):
    """One immutable daily metric record returned by API 3."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    metric_date: date = Field(alias="metricDate")
    publication_id: str | None = Field(alias="publicationId")
    source: Literal["ga4", "search_console", "manual"]
    users: int | None = Field(alias="users", default=None, ge=0)
    sessions: int | None = Field(alias="sessions", default=None, ge=0)
    page_views: int | None = Field(alias="pageViews", default=None, ge=0)
    clicks: int | None = Field(alias="clicks", default=None, ge=0)
    impressions: int | None = Field(alias="impressions", default=None, ge=0)
    click_through_rate: float | None = Field(alias="clickThroughRate", default=None, ge=0, le=1)
    average_position: float | None = Field(alias="averagePosition", default=None, ge=0)


class _SiteMetricsData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    siteMetrics: list[DailyMetric]


class _PublicationMetricsData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    publicationMetrics: list[DailyMetric]


_METRIC_FIELDS = "metricDate publicationId source users sessions pageViews clicks impressions clickThroughRate averagePosition"
SITE_METRICS_QUERY = (
    "query SiteMetrics($siteId: String!, $startDate: Date!, $endDate: Date!) "
    "{ siteMetrics(siteId: $siteId, startDate: $startDate, endDate: $endDate) "
    f"{{ {_METRIC_FIELDS} }} }}"
)
PUBLICATION_METRICS_QUERY = (
    "query PublicationMetrics($siteId: String!, $publicationId: String!, $startDate: Date!, $endDate: Date!) "
    "{ publicationMetrics(siteId: $siteId, publicationId: $publicationId, startDate: $startDate, endDate: $endDate) "
    f"{{ {_METRIC_FIELDS} }} }}"
)


def fetch_site_metrics(
    *,
    settings: Settings,
    sitio_id: UUID,
    inicio: datetime,
    fin: datetime,
    transport: httpx.BaseTransport | None = None,
) -> list[DailyMetric]:
    """Retrieve API 3 daily site metrics without aggregating provider values."""

    data = _fetch(
        settings=settings,
        query=SITE_METRICS_QUERY,
        variables=_date_variables(sitio_id, inicio, fin),
        response_model=_SiteMetricsData,
        transport=transport,
    )
    return data.siteMetrics


def fetch_publication_metrics(
    *,
    settings: Settings,
    sitio_id: UUID,
    publicacion_id: UUID,
    inicio: datetime,
    fin: datetime,
    transport: httpx.BaseTransport | None = None,
) -> list[DailyMetric]:
    """Retrieve API 3 daily metrics for one canonical CMS publication identifier."""

    variables = _date_variables(sitio_id, inicio, fin)
    variables["publicationId"] = str(publicacion_id)
    data = _fetch(
        settings=settings,
        query=PUBLICATION_METRICS_QUERY,
        variables=variables,
        response_model=_PublicationMetricsData,
        transport=transport,
    )
    return data.publicationMetrics


def _date_variables(sitio_id: UUID, inicio: datetime, fin: datetime) -> dict[str, str]:
    """API 3 operates on inclusive daily aggregates, rather than period totals."""

    return {
        "siteId": str(sitio_id),
        "startDate": inicio.date().isoformat(),
        "endDate": fin.date().isoformat(),
    }


def _fetch(
    *,
    settings: Settings,
    query: str,
    variables: dict[str, str],
    response_model: type[BaseModel],
    transport: httpx.BaseTransport | None,
) -> BaseModel:
    if settings.api3_base_url is None or settings.api3_service_token is None:
        raise API3MetricsError(503)
    try:
        with httpx.Client(
            base_url=settings.api3_base_url,
            timeout=httpx.Timeout(settings.api3_http_timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = client.post(
                "/graphql",
                json={"query": query, "variables": variables},
                headers={"Authorization": f"Bearer {settings.api3_service_token.get_secret_value()}"},
            )
    except httpx.TimeoutException as error:
        raise API3MetricsError(503) from error
    except httpx.RequestError as error:
        raise API3MetricsError(502) from error
    if response.status_code in {401, 403} or response.status_code >= 500 or response.is_redirect:
        raise API3MetricsError(502)
    if response.status_code != 200:
        raise API3MetricsError(502)
    try:
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("errors"):
            raise API3MetricsError(502)
        return response_model.model_validate(payload.get("data"))
    except (ValueError, ValidationError, TypeError) as error:
        raise API3MetricsError(502) from error
