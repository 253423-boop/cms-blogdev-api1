import asyncio
import hashlib
import queue
import threading
from copy import deepcopy
from uuid import UUID, uuid1, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.main import app
from app.models import EntregaPendiente, RevisionSitio, Sesion, Sitio, SolicitudConstruccion, Usuario
from app.services import construcciones as construcciones_service
from app.services.construcciones import request_construction
from app.services.errors import InvalidStateError


ORIGIN = "https://admin.test"
SHA256 = "a" * 64


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")


@pytest.fixture
def construction_factory():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []

    def create(*, revision: int = 1, with_revision: bool = True) -> tuple[Usuario, str, Sitio]:
        password = "Construction-password-42"
        user = Usuario(
            email=f"construction-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash(password),
            activo=True,
        )
        site = Sitio(
            sitio_id=uuid4(),
            slug=f"construction-{uuid4()}",
            nombre="Sitio de construccion",
            editorial_habilitado=True,
            revision_actual=revision,
        )
        with Session(get_engine(), expire_on_commit=False) as session:
            with session.begin():
                session.add_all([user, site])
                if with_revision:
                    session.add(
                        RevisionSitio(
                            sitio_id=site.sitio_id,
                            revision_sitio=revision,
                            snapshot_publico={"sitio": {"slug": site.slug}, "publicaciones": []},
                            checksum_snapshot=SHA256,
                            motivo="revision de construccion",
                        )
                    )
        user_ids.append(user.usuario_id)
        site_ids.append(site.sitio_id)
        return user, password, site

    yield create

    with get_engine().begin() as connection:
        request_ids = select(SolicitudConstruccion.solicitud_id).where(
            SolicitudConstruccion.sitio_id.in_(site_ids)
        )
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))


async def authenticate(client: httpx.AsyncClient, email: str, password: str) -> str:
    response = await client.post("/auth/login", json={"email": email, "password": password}, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    return response.headers[CSRF_HEADER_NAME]


def construction_headers(csrf_token: str, key: UUID) -> dict[str, str]:
    return {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf_token, "Idempotency-Key": str(key)}


def test_create_and_get_construction_are_atomic_and_authenticated(construction_factory) -> None:
    user, password, site = construction_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            with Session(get_engine()) as session:
                revision = session.get(RevisionSitio, (site.sitio_id, 1))
                assert revision is not None
                snapshot_before = deepcopy(revision.snapshot_publico)

            created = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 1},
                headers=construction_headers(csrf, uuid4()),
            )
            assert created.status_code == 202
            assert created.json() == {
                "solicitud_id": created.json()["solicitud_id"],
                "sitio_id": str(site.sitio_id),
                "revision_sitio": 1,
                "estado": "PENDIENTE",
                "artefacto_id": None,
                "checksum_artefacto": None,
                "ultimo_error": None,
            }
            request_id = UUID(created.json()["solicitud_id"])
            fetched = await client.get(f"/construcciones/{request_id}")
            assert fetched.status_code == 200
            assert fetched.json() == created.json()

            with Session(get_engine()) as session:
                request = session.get(SolicitudConstruccion, request_id)
                delivery = session.scalar(
                    select(EntregaPendiente).where(
                        EntregaPendiente.tipo == "CONSTRUIR",
                        EntregaPendiente.referencia_id == request_id,
                    )
                )
                revision = session.get(RevisionSitio, (site.sitio_id, 1))
                assert request is not None
                assert delivery is not None
                assert delivery.estado_entrega == "PENDIENTE"
                assert delivery.intentos_envio == 0
                assert revision is not None
                assert revision.snapshot_publico == snapshot_before

    run(scenario())


def test_construction_idempotency_and_current_revision_rules(construction_factory) -> None:
    user, password, site = construction_factory()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            key = uuid4()
            headers = construction_headers(csrf, key)
            first = await client.post(f"/sitios/{site.sitio_id}/construcciones", json={"revision_sitio": 1}, headers=headers)
            repeated = await client.post(f"/sitios/{site.sitio_id}/construcciones", json={"revision_sitio": 1}, headers=headers)
            assert first.status_code == 202
            assert repeated.status_code == 200
            assert repeated.json()["solicitud_id"] == first.json()["solicitud_id"]

            conflicting = await client.post(
                f"/sitios/{site.sitio_id}/construcciones", json={"revision_sitio": 2}, headers=headers
            )
            assert conflicting.status_code == 409
            assert conflicting.json()["detail"]["codigo"] == "RECURSO_DUPLICADO"

            independent = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 1},
                headers=construction_headers(csrf, uuid4()),
            )
            assert independent.status_code == 202
            assert independent.json()["solicitud_id"] != first.json()["solicitud_id"]

            with Session(get_engine()) as session:
                with session.begin():
                    db_site = session.get(Sitio, site.sitio_id)
                    assert db_site is not None
                    db_site.revision_actual = 2
                    session.add(
                        RevisionSitio(
                            sitio_id=site.sitio_id,
                            revision_sitio=2,
                            snapshot_publico={"sitio": {"slug": site.slug}, "publicaciones": []},
                            checksum_snapshot=SHA256,
                            motivo="revision posterior",
                        )
                    )

            late_retry = await client.post(
                f"/sitios/{site.sitio_id}/construcciones", json={"revision_sitio": 1}, headers=headers
            )
            assert late_retry.status_code == 200
            assert late_retry.json()["solicitud_id"] == first.json()["solicitud_id"]

            for invalid_revision in (0, 3):
                invalid = await client.post(
                    f"/sitios/{site.sitio_id}/construcciones",
                    json={"revision_sitio": invalid_revision},
                    headers=construction_headers(csrf, uuid4()),
                )
                assert invalid.status_code == 422
                assert invalid.json()["detail"]["codigo"] == "ESTADO_INVALIDO"

            with Session(get_engine()) as session:
                assert session.scalar(
                    select(func.count()).select_from(SolicitudConstruccion).where(
                        SolicitudConstruccion.sitio_id == site.sitio_id
                    )
                ) == 2
                assert session.scalar(
                    select(func.count()).select_from(EntregaPendiente).where(
                        EntregaPendiente.tipo == "CONSTRUIR",
                        EntregaPendiente.referencia_id.in_(
                            select(SolicitudConstruccion.solicitud_id).where(
                                SolicitudConstruccion.sitio_id == site.sitio_id
                            )
                        ),
                    )
                ) == 2

    run(scenario())


def test_construction_validation_and_security(construction_factory) -> None:
    user, password, site = construction_factory()
    _, _, no_revision_site = construction_factory(revision=0, with_revision=False)

    async def scenario() -> None:
        async with await new_client() as client:
            missing_session = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 1},
                headers={"Origin": ORIGIN, "Idempotency-Key": str(uuid4())},
            )
            assert missing_session.status_code == 401
            csrf = await authenticate(client, user.email, password)
            missing_csrf = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 1},
                headers={"Origin": ORIGIN, "Idempotency-Key": str(uuid4())},
            )
            assert missing_csrf.status_code == 403
            invalid_origin = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 1},
                headers={**construction_headers(csrf, uuid4()), "Origin": "https://invalid.test"},
            )
            assert invalid_origin.status_code == 403
            assert (await client.post(f"/sitios/{site.sitio_id}/construcciones", json={"revision_sitio": 1}, headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf})).status_code == 422
            for invalid_key in ("not-a-uuid", str(uuid4()).upper(), str(uuid1())):
                invalid = await client.post(
                    f"/sitios/{site.sitio_id}/construcciones",
                    json={"revision_sitio": 1},
                    headers={"Origin": ORIGIN, CSRF_HEADER_NAME: csrf, "Idempotency-Key": invalid_key},
                )
                assert invalid.status_code == 422

            assert (await client.get("/construcciones/not-a-uuid")).status_code == 422
            assert (await client.get(f"/construcciones/{uuid4()}")).status_code == 404
            assert (await client.get("/construcciones/not-a-uuid")).status_code == 422
            no_revision = await client.post(
                f"/sitios/{no_revision_site.sitio_id}/construcciones",
                json={"revision_sitio": 0},
                headers=construction_headers(csrf, uuid4()),
            )
            assert no_revision.status_code == 404
            missing_site = await client.post(
                f"/sitios/{uuid4()}/construcciones",
                json={"revision_sitio": 1},
                headers=construction_headers(csrf, uuid4()),
            )
            assert missing_site.status_code == 404

        async with await new_client() as unauthenticated:
            assert (await unauthenticated.get(f"/construcciones/{uuid4()}")).status_code == 401

    run(scenario())


def test_outbox_failure_rolls_back_construction(construction_factory, monkeypatch) -> None:
    user, _, site = construction_factory()

    def fail_delivery(*args, **kwargs):
        raise RuntimeError("fallo inducido de outbox")

    monkeypatch.setattr(construcciones_service, "EntregaPendiente", fail_delivery)
    with pytest.raises(RuntimeError, match="fallo inducido"):
        with Session(get_engine()) as session:
            with session.begin():
                request_construction(
                    session,
                    sitio_id=site.sitio_id,
                    revision_sitio=1,
                    solicitada_por=user.usuario_id,
                    clave_idempotencia=uuid4(),
                )
    with Session(get_engine()) as session:
        assert session.scalar(
            select(func.count()).select_from(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id == site.sitio_id)
        ) == 0


def test_openapi_documents_exactly_the_authorized_construction_endpoints() -> None:
    schema = app.openapi()
    construction_paths = {path for path in schema["paths"] if "construcciones" in path}
    assert construction_paths == {
        "/sitios/{sitio_id}/construcciones",
        "/construcciones/{solicitud_id}",
        "/construcciones/{solicitud_id}/acceso-preview",
        "/interno/construcciones/{solicitud_id}/resultado",
    }
    creation = schema["paths"]["/sitios/{sitio_id}/construcciones"]["post"]
    lookup = schema["paths"]["/construcciones/{solicitud_id}"]["get"]
    preview = schema["paths"]["/construcciones/{solicitud_id}/acceso-preview"]["post"]
    assert {"200", "202", "401", "403", "404", "409", "422"} <= set(creation["responses"])
    assert {"200", "401", "404", "422"} <= set(lookup["responses"])
    assert {"200", "401", "403", "404", "409", "503", "422"} <= set(preview["responses"])
    idempotency_header = next(
        parameter for parameter in creation["parameters"] if parameter["name"] == "Idempotency-Key"
    )
    assert idempotency_header["required"] is True
    assert idempotency_header["schema"]["pattern"] == (
        "^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    )


def test_concurrent_construction_requests_are_idempotent_per_key(construction_factory) -> None:
    user, _, site = construction_factory()
    first_ready = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    outcomes: queue.Queue[tuple[UUID, bool]] = queue.Queue()
    failures: queue.Queue[BaseException] = queue.Queue()
    key = uuid4()

    def create(hold_lock: bool, request_key: UUID) -> None:
        try:
            with Session(get_engine()) as session:
                with session.begin():
                    if not hold_lock:
                        second_started.set()
                    request, created = request_construction(
                        session,
                        sitio_id=site.sitio_id,
                        revision_sitio=1,
                        solicitada_por=user.usuario_id,
                        clave_idempotencia=request_key,
                    )
                    outcomes.put((request.solicitud_id, created))
                    if hold_lock:
                        first_ready.set()
                        assert release_first.wait(timeout=10)
        except BaseException as error:
            failures.put(error)

    first = threading.Thread(target=create, args=(True, key), daemon=True)
    second = threading.Thread(target=create, args=(False, key), daemon=True)
    first.start()
    assert first_ready.wait(timeout=10)
    second.start()
    assert second_started.wait(timeout=10)
    release_first.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive()
    assert not second.is_alive()
    if not failures.empty():
        raise failures.get()
    assert sorted(created for _, created in outcomes.queue) == [False, True]
    assert len({request_id for request_id, _ in outcomes.queue}) == 1

    with Session(get_engine()) as session:
        assert session.scalar(
            select(func.count()).select_from(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id == site.sitio_id)
        ) == 1
        assert session.scalar(
            select(func.count()).select_from(EntregaPendiente).where(
                EntregaPendiente.tipo == "CONSTRUIR",
                EntregaPendiente.referencia_id.in_(
                    select(SolicitudConstruccion.solicitud_id).where(
                        SolicitudConstruccion.sitio_id == site.sitio_id
                    )
                ),
            )
        ) == 1


def test_concurrent_construction_requests_with_different_keys_are_independent(construction_factory) -> None:
    user, _, site = construction_factory()
    first_ready = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    outcomes: queue.Queue[tuple[UUID, bool]] = queue.Queue()
    failures: queue.Queue[BaseException] = queue.Queue()

    def create(hold_lock: bool, request_key: UUID) -> None:
        try:
            with Session(get_engine()) as session:
                with session.begin():
                    if not hold_lock:
                        second_started.set()
                    request, created = request_construction(
                        session,
                        sitio_id=site.sitio_id,
                        revision_sitio=1,
                        solicitada_por=user.usuario_id,
                        clave_idempotencia=request_key,
                    )
                    outcomes.put((request.solicitud_id, created))
                    if hold_lock:
                        first_ready.set()
                        assert release_first.wait(timeout=10)
        except BaseException as error:
            failures.put(error)

    first = threading.Thread(target=create, args=(True, uuid4()), daemon=True)
    second = threading.Thread(target=create, args=(False, uuid4()), daemon=True)
    first.start()
    assert first_ready.wait(timeout=10)
    second.start()
    assert second_started.wait(timeout=10)
    release_first.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive()
    assert not second.is_alive()
    if not failures.empty():
        raise failures.get()
    assert all(created for _, created in outcomes.queue)
    assert len({request_id for request_id, _ in outcomes.queue}) == 2

    with Session(get_engine()) as session:
        assert session.scalar(
            select(func.count()).select_from(SolicitudConstruccion).where(
                SolicitudConstruccion.sitio_id == site.sitio_id
            )
        ) == 2


def test_construction_rejects_stale_revision_after_concurrent_revision_advance(construction_factory) -> None:
    user, _, site = construction_factory()
    revision_locked = threading.Event()
    construction_started = threading.Event()
    release_revision = threading.Event()
    failures: queue.Queue[BaseException] = queue.Queue()
    outcome: queue.Queue[str] = queue.Queue()

    def advance_revision() -> None:
        try:
            with Session(get_engine()) as session:
                with session.begin():
                    db_site = session.scalar(select(Sitio).where(Sitio.sitio_id == site.sitio_id).with_for_update())
                    assert db_site is not None
                    db_site.revision_actual = 2
                    session.add(
                        RevisionSitio(
                            sitio_id=site.sitio_id,
                            revision_sitio=2,
                            snapshot_publico={"sitio": {"slug": site.slug}, "publicaciones": []},
                            checksum_snapshot=SHA256,
                            motivo="avance concurrente",
                        )
                    )
                    session.flush()
                    revision_locked.set()
                    assert release_revision.wait(timeout=10)
        except BaseException as error:
            failures.put(error)

    def request_stale_revision() -> None:
        try:
            assert revision_locked.wait(timeout=10)
            construction_started.set()
            with Session(get_engine()) as session:
                with session.begin():
                    request_construction(
                        session,
                        sitio_id=site.sitio_id,
                        revision_sitio=1,
                        solicitada_por=user.usuario_id,
                        clave_idempotencia=uuid4(),
                    )
            outcome.put("created")
        except InvalidStateError:
            outcome.put("stale")
        except BaseException as error:
            failures.put(error)

    revision_thread = threading.Thread(target=advance_revision, daemon=True)
    construction_thread = threading.Thread(target=request_stale_revision, daemon=True)
    revision_thread.start()
    assert revision_locked.wait(timeout=10)
    construction_thread.start()
    assert construction_started.wait(timeout=10)
    release_revision.set()
    revision_thread.join(timeout=10)
    construction_thread.join(timeout=10)
    assert not revision_thread.is_alive()
    assert not construction_thread.is_alive()
    if not failures.empty():
        raise failures.get()
    assert outcome.get_nowait() == "stale"

    with Session(get_engine()) as session:
        assert session.scalar(
            select(func.count()).select_from(SolicitudConstruccion).where(
                SolicitudConstruccion.sitio_id == site.sitio_id
            )
        ) == 0
        assert session.scalar(
            select(func.count()).select_from(EntregaPendiente).where(
                EntregaPendiente.tipo == "CONSTRUIR",
                EntregaPendiente.referencia_id.in_(
                    select(SolicitudConstruccion.solicitud_id).where(
                        SolicitudConstruccion.sitio_id == site.sitio_id
                    )
                ),
            )
        ) == 0
