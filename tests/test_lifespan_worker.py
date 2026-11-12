import asyncio
import threading

import httpx
import pytest

from app.core.config import Settings
from app.core.database import DatabaseConnectionError
from app.main import create_app, lifespan
from app.workers.outbox import run_worker


def test_lifespan_starts_and_stops_worker_cleanly(monkeypatch) -> None:
    started_event = threading.Event()
    stopped_event = threading.Event()

    def fake_run_worker(*, once: bool = False, stop_event: threading.Event | None = None, settings: Settings | None = None) -> None:
        started_event.set()
        if stop_event:
            stop_event.wait(timeout=5.0)
        stopped_event.set()

    monkeypatch.setattr("app.main.run_worker", fake_run_worker)
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None, run_outbox_worker=True))

    async def scenario() -> None:
        app = create_app()
        async with lifespan(app):
            assert started_event.wait(timeout=2.0) is True
            thread = getattr(app.state, "outbox_worker_thread", None)
            assert thread is not None
            assert thread.is_alive()

        assert stopped_event.wait(timeout=2.0) is True
        assert thread.is_alive() is False

    asyncio.run(scenario())


def test_lifespan_disabled_does_not_start_worker(monkeypatch) -> None:
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None, run_outbox_worker=False))

    async def scenario() -> None:
        app = create_app()
        async with lifespan(app):
            thread = getattr(app.state, "outbox_worker_thread", None)
            assert thread is None

    asyncio.run(scenario())


def test_lifespan_prevents_duplicate_workers(monkeypatch) -> None:
    spawn_count = 0
    gate = threading.Event()

    def fake_run_worker(*, once: bool = False, stop_event: threading.Event | None = None, settings: Settings | None = None) -> None:
        nonlocal spawn_count
        spawn_count += 1
        gate.wait(timeout=5.0)

    monkeypatch.setattr("app.main.run_worker", fake_run_worker)
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None, run_outbox_worker=True))

    async def scenario() -> None:
        app = create_app()
        async with lifespan(app):
            first_thread = app.state.outbox_worker_thread
            assert first_thread.is_alive()
            assert spawn_count == 1

            async with lifespan(app):
                assert spawn_count == 1
                assert app.state.outbox_worker_thread is first_thread

            gate.set()

    asyncio.run(scenario())


def test_http_requests_respond_without_blocking_while_worker_runs(monkeypatch) -> None:
    monkeypatch.setattr("app.main.run_worker", lambda **kwargs: kwargs.get("stop_event", threading.Event()).wait(timeout=5.0))
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None, run_outbox_worker=True))

    async def scenario() -> None:
        app = create_app()
        async with lifespan(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                response = await client.get("/health")
                assert response.status_code == 200
                assert response.json() == {"status": "ok"}

    asyncio.run(scenario())


def test_outbox_worker_handles_database_error_without_crashing(monkeypatch) -> None:
    stop_event = threading.Event()
    call_count = 0

    def fail_database_connection() -> None:
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            stop_event.set()
        raise DatabaseConnectionError("Postgres unreachable")

    monkeypatch.setattr("app.workers.outbox.check_database_connection", fail_database_connection)
    test_settings = Settings(_env_file=None, outbox_poll_interval_seconds=0.01)

    run_worker(once=False, stop_event=stop_event, settings=test_settings)
    assert call_count >= 2


def test_outbox_worker_independent_cli_mode(monkeypatch) -> None:
    executed = False

    def fake_process_batch(*args, **kwargs) -> int:
        nonlocal executed
        executed = True
        return 0

    monkeypatch.setattr("app.workers.outbox.check_database_connection", lambda: None)
    monkeypatch.setattr("app.workers.outbox.process_batch", fake_process_batch)

    test_settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://user:pass@localhost:5432/cms_blogdev",
        api2_base_url="http://127.0.0.1:8001",
        api2_outbound_service_token="x" * 43,
    )

    run_worker(once=True, settings=test_settings)
    assert executed is True
