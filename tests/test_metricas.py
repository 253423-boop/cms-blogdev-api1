from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.controllers import editorial as editorial_routes
from app.core.config import Settings
from app.core.database import get_engine
from app.main import app
from app.models import Sesion, Sitio, Usuario
from app.services.api3_metricas import (
    API3MetricsError,
    DailyMetric,
    fetch_publication_metrics,
    fetch_site_metrics,
)


TOKEN = "c" * 43


def settings() -> Settings:
    return Settings(
        api3_base_url="https://api3.test",
        api3_service_token=TOKEN,
        api3_http_timeout_seconds=2,
    )


def graphql_metric(**overrides: object) -> dict[str, object]:
    metric = {
        "metricDate": "2026-10-01",
        "publicationId": None,
        "source": "ga4",
        "users": 12,
        "sessions": 15,
        "pageViews": 18,
        "clicks": None,
        "impressions": None,
        "clickThroughRate": None,
        "averagePosition": None,
    }
    metric.update(overrides)
    return metric


def test_site_metrics_contract_uses_daily_graphql_records() -> None:
    sitio_id = uuid4()
    inicio = datetime(2026, 10, 1, tzinfo=timezone.utc)
    fin = datetime(2026, 10, 2, tzinfo=timezone.utc)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={"data": {"siteMetrics": [graphql_metric()]}},
            request=request,
        )

    records = fetch_site_metrics(
        settings=settings(),
        sitio_id=sitio_id,
        inicio=inicio,
        fin=fin,
        transport=httpx.MockTransport(handler),
    )

    assert records == [
        DailyMetric(
            metric_date=date(2026, 10, 1),
            publication_id=None,
            source="ga4",
            users=12,
            sessions=15,
            page_views=18,
        )
    ]
    assert captured[0].method == "POST" and captured[0].url.path == "/graphql"
    assert captured[0].headers["authorization"] == f"Bearer {TOKEN}"
    payload = json.loads(captured[0].content)
    assert "siteMetrics" in payload["query"]
    assert payload["variables"] == {
        "siteId": str(sitio_id),
        "startDate": "2026-10-01",
        "endDate": "2026-10-02",
    }


def test_publication_metrics_contract_preserves_search_console_fields() -> None:
    sitio_id = uuid4()
    publicacion_id = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "publicationMetrics": [
                        graphql_metric(
                            publicationId=str(publicacion_id),
                            source="search_console",
                            users=None,
                            sessions=None,
                            pageViews=None,
                            clicks=3,
                            impressions=10,
                            clickThroughRate=0.3,
                            averagePosition=4.5,
                        )
                    ]
                }
            },
            request=request,
        )

    records = fetch_publication_metrics(
        settings=settings(),
        sitio_id=sitio_id,
        publicacion_id=publicacion_id,
        inicio=datetime(2026, 10, 1, tzinfo=timezone.utc),
        fin=datetime(2026, 10, 2, tzinfo=timezone.utc),
        transport=httpx.MockTransport(handler),
    )

    assert records[0].publication_id == str(publicacion_id)
    assert records[0].source == "search_console"
    assert (records[0].clicks, records[0].impressions) == (3, 10)
    assert records[0].users is None


@pytest.mark.parametrize("field", ["siteMetrics", "publicationMetrics"])
def test_metrics_clients_preserve_empty_responses(field: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {field: []}}, request=request)

    kwargs = {
        "settings": settings(),
        "sitio_id": uuid4(),
        "inicio": datetime(2026, 10, 1, tzinfo=timezone.utc),
        "fin": datetime(2026, 10, 2, tzinfo=timezone.utc),
        "transport": httpx.MockTransport(handler),
    }
    records = (
        fetch_site_metrics(**kwargs)
        if field == "siteMetrics"
        else fetch_publication_metrics(publicacion_id=uuid4(), **kwargs)
    )

    assert records == []


@pytest.mark.parametrize("status_code", [401, 403, 500, 502, 503, 302])
def test_graphql_authentication_and_http_failures_are_mapped_safely(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={"location": "https://other.test"} if status_code == 302 else {},
            request=request,
        )

    with pytest.raises(API3MetricsError) as error:
        fetch_site_metrics(
            settings=settings(),
            sitio_id=uuid4(),
            inicio=datetime.now(timezone.utc),
            fin=datetime.now(timezone.utc),
            transport=httpx.MockTransport(handler),
        )
    assert error.value.status_code == 502


def test_graphql_errors_and_invalid_payloads_are_not_metrics() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"errors": [{"message": "Unauthorized"}], "data": {"siteMetrics": []}},
            request=request,
        )

    with pytest.raises(API3MetricsError) as error:
        fetch_site_metrics(
            settings=settings(),
            sitio_id=uuid4(),
            inicio=datetime.now(timezone.utc),
            fin=datetime.now(timezone.utc),
            transport=httpx.MockTransport(handler),
        )
    assert error.value.status_code == 502


def test_metrics_configuration_is_required() -> None:
    with pytest.raises(API3MetricsError) as error:
        fetch_site_metrics(
            settings=Settings(api3_base_url=None, api3_service_token=None),
            sitio_id=uuid4(),
            inicio=datetime.now(timezone.utc),
            fin=datetime.now(timezone.utc),
        )
    assert error.value.status_code == 503


@pytest.fixture
def metrics_resources():
    user = Usuario(
        usuario_id=uuid4(),
        email=f"metrics-{uuid4()}@example.test",
        password_hash=PasswordHasher().hash("Metrics-password-42"),
        activo=True,
    )
    site = Sitio(
        sitio_id=uuid4(),
        slug=f"metrics-{uuid4()}",
        nombre="Metricas",
        editorial_habilitado=True,
        revision_actual=0,
    )
    with Session(get_engine(), expire_on_commit=False) as session:
        with session.begin():
            session.add_all([user, site])
    yield user, site
    with get_engine().begin() as connection:
        connection.execute(delete(Sesion).where(Sesion.usuario_id == user.usuario_id))
        connection.execute(delete(Sitio).where(Sitio.sitio_id == site.sitio_id))
        connection.execute(delete(Usuario).where(Usuario.usuario_id == user.usuario_id))


def run(coroutine):
    import asyncio

    return asyncio.run(coroutine)


async def login(client: httpx.AsyncClient, user: Usuario) -> None:
    response = await client.post(
        "/auth/login",
        json={"email": user.email, "password": "Metrics-password-42"},
        headers={"Origin": "https://admin.test"},
    )
    assert response.status_code == 200


def test_site_metrics_route_is_administrative_and_returns_daily_records(
    metrics_resources, monkeypatch
) -> None:
    user, site = metrics_resources
    calls: list[UUID] = []

    def fake_fetch(*, sitio_id: UUID, **_kwargs) -> list[DailyMetric]:
        calls.append(sitio_id)
        return [
            DailyMetric(
                metric_date=date(2026, 10, 1),
                publication_id=None,
                source="ga4",
                users=12,
                sessions=15,
                page_views=18,
            )
        ]

    monkeypatch.setattr(editorial_routes, "fetch_site_metrics", fake_fetch)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            assert (await client.get(f"/sitios/{site.sitio_id}/metricas")).status_code == 401
            await login(client, user)
            response = await client.get(
                f"/sitios/{site.sitio_id}/metricas?periodo_inicio=2026-10-01T00:00:00Z&periodo_fin=2026-10-02T00:00:00Z"
            )
            assert response.status_code == 200
            assert response.json()["metricas"] == [
                {
                    "metric_date": "2026-10-01",
                    "publication_id": None,
                    "source": "ga4",
                    "users": 12,
                    "sessions": 15,
                    "page_views": 18,
                    "clicks": None,
                    "impressions": None,
                    "click_through_rate": None,
                    "average_position": None,
                }
            ]

    run(scenario())
    assert calls == [site.sitio_id]


def test_publication_metrics_route_checks_site_ownership(metrics_resources, monkeypatch) -> None:
    user, site = metrics_resources
    publication_id = uuid4()
    calls: list[tuple[UUID, UUID]] = []
    monkeypatch.setattr(
        editorial_routes,
        "get_publication",
        lambda *_args: SimpleNamespace(sitio_id=site.sitio_id),
    )

    def fake_fetch(*, sitio_id: UUID, publicacion_id: UUID, **_kwargs) -> list[DailyMetric]:
        calls.append((sitio_id, publicacion_id))
        return []

    monkeypatch.setattr(editorial_routes, "fetch_publication_metrics", fake_fetch)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            await login(client, user)
            response = await client.get(
                f"/sitios/{site.sitio_id}/publicaciones/{publication_id}/metricas?periodo_inicio=2026-10-01T00:00:00Z&periodo_fin=2026-10-02T00:00:00Z"
            )
            assert response.status_code == 200
            assert response.json()["metricas"] == []

    run(scenario())
    assert calls == [(site.sitio_id, publication_id)]


def test_publication_metrics_route_rejects_other_site(metrics_resources, monkeypatch) -> None:
    user, site = metrics_resources
    monkeypatch.setattr(
        editorial_routes,
        "get_publication",
        lambda *_args: SimpleNamespace(sitio_id=uuid4()),
    )
    monkeypatch.setattr(
        editorial_routes,
        "fetch_publication_metrics",
        lambda **_kwargs: pytest.fail("API 3 no debe consultarse"),
    )

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            await login(client, user)
            response = await client.get(f"/sitios/{site.sitio_id}/publicaciones/{uuid4()}/metricas")
            assert response.status_code == 404

    run(scenario())


def test_metrics_route_rejects_invalid_period_without_api3(metrics_resources, monkeypatch) -> None:
    user, site = metrics_resources
    monkeypatch.setattr(
        editorial_routes,
        "fetch_site_metrics",
        lambda **_kwargs: pytest.fail("API 3 no debe consultarse"),
    )

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            await login(client, user)
            response = await client.get(
                f"/sitios/{site.sitio_id}/metricas?periodo_inicio=2026-10-02T00:00:00Z&periodo_fin=2026-10-01T00:00:00Z"
            )
            assert response.status_code == 422

    run(scenario())
