from threading import Event

import pytest
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.core.database import DatabaseConnectionError
from app.workers import outbox as worker


def settings() -> Settings:
    return Settings(
        api2_base_url="https://api2.test",
        api2_outbound_service_token="b" * 43,
        outbox_poll_interval_seconds=0.01,
        outbox_retry_base_seconds=2,
        outbox_retry_max_seconds=8,
    )


def test_retry_backoff_is_bounded() -> None:
    configured = settings()
    assert worker._retry_delay(attempts=1, settings=configured) == 2
    assert worker._retry_delay(attempts=3, settings=configured) == 8
    assert worker._retry_delay(attempts=100, settings=configured) == 8


def test_worker_once_processes_one_batch_and_closes_client(monkeypatch) -> None:
    events: list[str] = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            events.append("created")

        def close(self) -> None:
            events.append("closed")

    monkeypatch.setattr(worker, "API2DispatchClient", Client)
    monkeypatch.setattr(worker, "check_database_connection", lambda: events.append("checked"))
    monkeypatch.setattr(worker, "get_session_factory", lambda: object())
    monkeypatch.setattr(worker, "process_batch", lambda **_kwargs: events.append("batch"))

    worker.run_worker(once=True, settings=settings())

    assert events == ["checked", "created", "batch", "closed"]


def test_worker_continuous_stops_without_starting_another_batch(monkeypatch) -> None:
    events: list[str] = []
    stopped = Event()

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        def close(self) -> None:
            events.append("closed")

    def batch(**_kwargs) -> int:
        events.append("batch")
        stopped.set()
        return 0

    monkeypatch.setattr(worker, "API2DispatchClient", Client)
    monkeypatch.setattr(worker, "check_database_connection", lambda: None)
    monkeypatch.setattr(worker, "get_session_factory", lambda: object())
    monkeypatch.setattr(worker, "process_batch", batch)

    worker.run_worker(once=False, stop_event=stopped, settings=settings())

    assert events == ["batch", "closed"]


def test_worker_recovers_from_database_connection_failure(monkeypatch, caplog) -> None:
    events: list[str] = []
    stopped = Event()
    attempts = 0

    class Client:
        def __init__(self, **_kwargs) -> None:
            events.append("created")

        def close(self) -> None:
            events.append("closed")

    def check_database() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError("SELECT 1", {}, RuntimeError("database unavailable"))
        events.append("checked")

    def batch(**_kwargs) -> int:
        events.append("batch")
        stopped.set()
        return 0

    monkeypatch.setattr(worker, "API2DispatchClient", Client)
    monkeypatch.setattr(worker, "check_database_connection", check_database)
    monkeypatch.setattr(worker, "get_session_factory", lambda: object())
    monkeypatch.setattr(worker, "process_batch", batch)

    worker.run_worker(once=False, stop_event=stopped, settings=settings())

    assert attempts == 2
    assert events == ["checked", "created", "batch", "closed"]
    assert "outbox_database_unavailable" in caplog.text
    assert "database unavailable" not in caplog.text


def test_worker_recovers_when_batch_loses_database_connection(monkeypatch) -> None:
    events: list[str] = []
    stopped = Event()
    batches = 0

    class Client:
        def __init__(self, **_kwargs) -> None:
            events.append("created")

        def close(self) -> None:
            events.append("closed")

    def batch(**_kwargs) -> int:
        nonlocal batches
        batches += 1
        if batches == 1:
            raise OperationalError("SELECT 1", {}, RuntimeError("database unavailable"))
        events.append("batch")
        stopped.set()
        return 0

    monkeypatch.setattr(worker, "API2DispatchClient", Client)
    monkeypatch.setattr(worker, "check_database_connection", lambda: events.append("checked"))
    monkeypatch.setattr(worker, "get_session_factory", lambda: object())
    monkeypatch.setattr(worker, "process_batch", batch)

    worker.run_worker(once=False, stop_event=stopped, settings=settings())

    assert batches == 2
    assert events == ["checked", "created", "checked", "batch", "closed"]


def test_worker_once_reports_database_failure_without_retrying(monkeypatch, caplog) -> None:
    class Client:
        def __init__(self, **_kwargs) -> None:
            pytest.fail("El cliente no debe crearse si PostgreSQL no esta disponible.")

    monkeypatch.setattr(worker, "API2DispatchClient", Client)
    monkeypatch.setattr(
        worker,
        "check_database_connection",
        lambda: (_ for _ in ()).throw(OperationalError("SELECT 1", {}, RuntimeError("database unavailable"))),
    )

    with pytest.raises(DatabaseConnectionError, match="no pudo acceder a PostgreSQL"):
        worker.run_worker(once=True, settings=settings())

    assert "outbox_database_unavailable" in caplog.text
    assert "database unavailable" not in caplog.text


def test_worker_does_not_hide_programming_errors(monkeypatch) -> None:
    events: list[str] = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            events.append("created")

        def close(self) -> None:
            events.append("closed")

    monkeypatch.setattr(worker, "API2DispatchClient", Client)
    monkeypatch.setattr(worker, "check_database_connection", lambda: None)
    monkeypatch.setattr(worker, "get_session_factory", lambda: object())
    monkeypatch.setattr(
        worker, "process_batch", lambda **_kwargs: (_ for _ in ()).throw(ValueError("programming error"))
    )

    with pytest.raises(ValueError, match="programming error"):
        worker.run_worker(once=False, settings=settings())

    assert events == ["created", "closed"]
