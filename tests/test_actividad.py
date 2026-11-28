import asyncio
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.main import app
from app.models import (
    Actividad,
    Categoria,
    EntregaPendiente,
    OrdenDespliegue,
    Plantilla,
    Publicacion,
    RevisionSitio,
    Sesion,
    Sitio,
    SolicitudConstruccion,
    Usuario,
)
from app.seed import STANDARD_TEMPLATE_STRUCTURE
from app.services.actividad import _sanitize_metadata, registrar_actividad

ORIGIN = "https://admin.test"


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")


@pytest.fixture
def test_setup():
    engine = get_engine()
    created_users: list[UUID] = []
    created_sites: list[UUID] = []
    template_created = False

    def make_user(email: str | None = None) -> tuple[Usuario, str]:
        password = "Admin-password-42!"
        user = Usuario(
            email=email or f"admin-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash(password),
            activo=True,
        )
        with Session(engine) as session:
            session.add(user)
            session.commit()
            session.refresh(user)
            created_users.append(user.usuario_id)
            return user, password

    def make_site(slug: str | None = None) -> Sitio:
        nonlocal template_created
        site = Sitio(
            slug=slug or f"site-{uuid4().hex[:8]}",
            nombre="Sitio de Pruebas",
            url_publica="https://test.blogdev.internal",
            editorial_habilitado=True,
            revision_actual=0,
        )
        with Session(engine) as session:
            session.add(site)
            # Ensure standard template exists
            template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
            if template is None:
                template = Plantilla(
                    plantilla_id=uuid4(),
                    nombre="Estándar",
                    estructura=STANDARD_TEMPLATE_STRUCTURE,
                )
                session.add(template)
                template_created = True
            # Add initial revision
            revision = RevisionSitio(
                sitio_id=site.sitio_id,
                revision_sitio=0,
                snapshot_publico={"sitio": site.slug, "publicaciones": []},
                checksum_snapshot="0" * 64,
                motivo="Inicial",
            )
            session.add(revision)
            session.commit()
            session.refresh(site)
            created_sites.append(site.sitio_id)
            return site

    yield {"make_user": make_user, "make_site": make_site}

    # Teardown
    with engine.begin() as connection:
        if created_users:
            connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(created_users)))
        if created_sites:
            connection.execute(delete(EntregaPendiente))
            connection.execute(delete(Actividad).where(Actividad.sitio_id.in_(created_sites)))
            connection.execute(delete(OrdenDespliegue).where(OrdenDespliegue.sitio_id.in_(created_sites)))
            connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(created_sites)))
            connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(created_sites)))
            connection.execute(delete(Publicacion).where(Publicacion.sitio_id.in_(created_sites)))
            connection.execute(delete(Categoria).where(Categoria.sitio_id.in_(created_sites)))
            connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(created_sites)))
        if created_users:
            connection.execute(delete(Actividad).where(Actividad.usuario_id.in_(created_users)))
            connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(created_users)))
        if template_created:
            connection.execute(delete(Plantilla).where(Plantilla.nombre == "Estándar"))


async def authenticate(client: httpx.AsyncClient, email: str, password: str) -> str:
    response = await client.post(
        "/auth/login", json={"email": email, "password": password}, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 200, f"Login failed: {response.text}"
    return response.headers[CSRF_HEADER_NAME]


def test_actividad_endpoint_requires_auth() -> None:
    async def scenario():
        async with await new_client() as client:
            response = await client.get("/actividad")
            assert response.status_code == 401
            assert response.json()["detail"]["codigo"] == "SESION_INVALIDA"

    run(scenario())


def test_actividad_lifecycle_recording(test_setup) -> None:
    async def scenario():
        user, password = test_setup["make_user"]()
        site = test_setup["make_site"]()

        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            # 1. Create Category
            cat_resp = await client.post(
                "/categorias",
                json={
                    "sitio_id": str(site.sitio_id),
                    "nombre": "Arquitectura Software",
                    "slug": "arquitectura-software",
                },
                headers=headers,
            )
            assert cat_resp.status_code == 201
            cat_id = cat_resp.json()["categoria_id"]

            # 2. Create Draft Publication
            pub_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "categoria_id": cat_id,
                    "titulo": "Implementación de Auditoría Segura",
                    "slug": "implementacion-auditoria-segura",
                    "contenido": "<p>Contenido detallado de auditoría</p>",
                },
                headers=headers,
            )
            assert pub_resp.status_code == 201
            pub_id = pub_resp.json()["publicacion_id"]

            # 3. Update Draft Publication
            upd_resp = await client.patch(
                f"/publicaciones/{pub_id}",
                json={
                    "revision_esperada": 1,
                    "titulo": "Implementación de Auditoría Segura y Verificada",
                },
                headers=headers,
            )
            assert upd_resp.status_code == 200

            # 4. Publish Publication
            publ_resp = await client.post(
                f"/publicaciones/{pub_id}/publicar",
                json={"revision_esperada": 2},
                headers=headers,
            )
            assert publ_resp.status_code == 200

            # 5. Archive Publication
            arch_resp = await client.post(
                f"/publicaciones/{pub_id}/archivar",
                json={"revision_esperada": 3},
                headers=headers,
            )
            assert arch_resp.status_code == 200

            # 6. Query /actividad and verify events
            act_resp = await client.get("/actividad", headers=headers)
            assert act_resp.status_code == 200
            data = act_resp.json()
            assert data["total"] >= 5

            actions = [item["tipo_accion"] for item in data["items"]]
            assert "PUBLICACION_ARCHIVADA" in actions
            assert "PUBLICACION_PUBLICADA" in actions
            assert "BORRADOR_ACTUALIZADO" in actions
            assert "BORRADOR_CREADO" in actions
            assert "CATEGORIA_CREADA" in actions

            # Check that user email and site name are populated
            arch_event = next(i for i in data["items"] if i["tipo_accion"] == "PUBLICACION_ARCHIVADA")
            assert arch_event["usuario_email"] == user.email
            assert arch_event["sitio_id"] == str(site.sitio_id)
            assert arch_event["sitio_nombre"] == site.nombre
            assert arch_event["modulo"] == "PUBLICACIONES"
            assert arch_event["estado_resultado"] == "EXITO"

    run(scenario())


def test_actividad_failed_operation_rolls_back_and_leaves_no_log(test_setup) -> None:
    async def scenario():
        user, password = test_setup["make_user"]()
        site = test_setup["make_site"]()

        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            # Get initial activity count
            initial_resp = await client.get("/actividad", headers=headers)
            assert initial_resp.status_code == 200
            initial_count = initial_resp.json()["total"]

            # Intentional failure: Create publication with non-existent category
            fake_cat_id = str(uuid4())
            bad_pub = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "categoria_id": fake_cat_id,
                    "titulo": "Borrador Invalido",
                    "slug": "borrador-invalido",
                    "contenido": "<p>Falla esperada</p>",
                },
                headers=headers,
            )
            assert bad_pub.status_code == 422

            # Check activity count did NOT increase
            after_resp = await client.get("/actividad", headers=headers)
            assert after_resp.status_code == 200
            assert after_resp.json()["total"] == initial_count

    run(scenario())


def test_actividad_pagination_and_filters(test_setup) -> None:
    async def scenario():
        user, password = test_setup["make_user"]()
        site_a = test_setup["make_site"]()
        site_b = test_setup["make_site"]()

        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            # Create categories on site_a and site_b
            for i in range(3):
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(site_a.sitio_id), "nombre": f"Cat A {i}", "slug": f"cat-a-{i}-{uuid4().hex[:4]}"},
                    headers=headers,
                )
            for i in range(2):
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(site_b.sitio_id), "nombre": f"Cat B {i}", "slug": f"cat-b-{i}-{uuid4().hex[:4]}"},
                    headers=headers,
                )

            # Filter by site_a
            resp_a = await client.get(f"/actividad?sitio_id={site_a.sitio_id}", headers=headers)
            assert resp_a.status_code == 200
            items_a = resp_a.json()["items"]
            assert all(item["sitio_id"] == str(site_a.sitio_id) for item in items_a)
            assert len(items_a) >= 3

            # Filter by module CATEGORIAS
            resp_mod = await client.get("/actividad?modulo=CATEGORIAS", headers=headers)
            assert resp_mod.status_code == 200
            items_mod = resp_mod.json()["items"]
            assert all(item["modulo"] == "CATEGORIAS" for item in items_mod)

            # Pagination limit and offset
            paged_resp = await client.get("/actividad?limit=2&offset=1", headers=headers)
            assert paged_resp.status_code == 200
            paged_data = paged_resp.json()
            assert len(paged_data["items"]) <= 2
            assert paged_data["limit"] == 2
            assert paged_data["offset"] == 1

            # Chronological descending order
            all_resp = await client.get("/actividad?limit=10", headers=headers)
            timestamps = [item["creado_en"] for item in all_resp.json()["items"]]
            assert timestamps == sorted(timestamps, reverse=True)

    run(scenario())


def test_actividad_metadata_sanitization() -> None:
    dirty_metadata = {
        "revision_sitio": 5,
        "password": "super-secret-password",
        "password_hash": "$argon2id$...hash",
        "api_token": "secret_token_abc123",
        "session_cookie": "cms_blogdev_session=xyz",
        "authorization_header": "Bearer secret",
        "nested": {
            "auth_key": "hidden",
            "safe_key": "visible",
        },
    }
    clean = _sanitize_metadata(dirty_metadata)
    assert "password" not in clean
    assert "password_hash" not in clean
    assert "api_token" not in clean
    assert "session_cookie" not in clean
    assert "authorization_header" not in clean
    assert clean["revision_sitio"] == 5
    assert clean["nested"] == {"safe_key": "visible"}


def test_actividad_records_construction(test_setup) -> None:
    async def scenario():
        user, password = test_setup["make_user"]()
        site = test_setup["make_site"]()

        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            idempotency_key = str(uuid4())
            headers = {
                "Origin": ORIGIN,
                "CSRF-Header-Name": csrf,
                CSRF_HEADER_NAME: csrf,
                "Idempotency-Key": idempotency_key,
            }

            # Request construction
            const_resp = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 0},
                headers=headers,
            )
            assert const_resp.status_code == 202

            # Query activity
            act_resp = await client.get("/actividad?modulo=DESPLIEGUE", headers=headers)
            assert act_resp.status_code == 200
            items = act_resp.json()["items"]
            assert len(items) >= 1
            const_act = next(i for i in items if i["tipo_accion"] == "CONSTRUCCION_SOLICITADA")
            assert const_act["sitio_id"] == str(site.sitio_id)
            assert const_act["usuario_email"] == user.email

            # Idempotent replay: same idempotency key does not add duplicate activity
            initial_count = act_resp.json()["total"]
            replay_resp = await client.post(
                f"/sitios/{site.sitio_id}/construcciones",
                json={"revision_sitio": 0},
                headers=headers,
            )
            assert replay_resp.status_code == 200

            act_resp_after = await client.get("/actividad?modulo=DESPLIEGUE", headers=headers)
            assert act_resp_after.json()["total"] == initial_count

    run(scenario())
