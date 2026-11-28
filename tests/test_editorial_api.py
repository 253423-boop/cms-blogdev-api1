import asyncio
from copy import deepcopy
import hashlib
import threading
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.database import get_engine
from app.core.security import CSRF_HEADER_NAME
from app.controllers import editorial as editorial_routes
from app.main import app
from app.models import (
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
from app.services import plantillas as plantillas_service
from app.services import categorias as categorias_service
from app.services import publicaciones as publicaciones_service
from app.services.errors import ValidationError
from app.services.plantillas import update_standard_template
from app.services.revisiones import canonicalize_snapshot, create_public_revision


ORIGIN = "https://admin.test"


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")


@pytest.fixture
def editorial_factory():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []
    template_created = False
    template_original: tuple[dict, int] | None = None

    def create_user() -> tuple[Usuario, str]:
        password = "Editorial-password-42"
        user = Usuario(
            email=f"editorial-{uuid4()}@example.test",
            password_hash=PasswordHasher().hash(password),
            activo=True,
        )
        with Session(get_engine()) as session:
            with session.begin():
                session.add(user)
            user_ids.append(user.usuario_id)
        return user, password

    def create_site(*, editorial_habilitado: bool = True) -> Sitio:
        site = Sitio(
            slug=f"sitio-{uuid4()}",
            nombre="Sitio editorial",
            editorial_habilitado=editorial_habilitado,
        )
        with Session(get_engine()) as session:
            with session.begin():
                session.add(site)
            site_ids.append(site.sitio_id)
        return site

    def ensure_template() -> UUID:
        nonlocal template_created, template_original
        with Session(get_engine()) as session:
            with session.begin():
                template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
                if template is None:
                    template = Plantilla(nombre="Estándar", estructura=STANDARD_TEMPLATE_STRUCTURE)
                    session.add(template)
                    session.flush()
                    template_created = True
                elif template_original is None:
                    template_original = (deepcopy(template.estructura), template.revision_plantilla)
                template_id = template.plantilla_id
            return template_id

    yield create_user, create_site, ensure_template

    with get_engine().begin() as connection:
        order_ids = select(OrdenDespliegue.orden_id).where(OrdenDespliegue.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(order_ids)))
        connection.execute(delete(OrdenDespliegue).where(OrdenDespliegue.sitio_id.in_(site_ids)))
        request_ids = select(SolicitudConstruccion.solicitud_id).where(SolicitudConstruccion.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Publicacion).where(Publicacion.sitio_id.in_(site_ids)))
        connection.execute(delete(Categoria).where(Categoria.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Usuario).where(Usuario.usuario_id.in_(user_ids)))
        if template_created:
            connection.execute(delete(Plantilla).where(Plantilla.nombre == "Estándar"))
        elif template_original is not None:
            connection.execute(
                update(Plantilla)
                .where(Plantilla.nombre == "Estándar")
                .values(
                    estructura=template_original[0],
                    revision_plantilla=template_original[1],
                )
            )


async def authenticate(client: httpx.AsyncClient, email: str, password: str) -> str:
    response = await client.post(
        "/auth/login", json={"email": email, "password": password}, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 200
    return response.headers[CSRF_HEADER_NAME]


def assert_session_cookie_renewed(response: httpx.Response) -> None:
    cookies = [
        value
        for value in response.headers.get_list("set-cookie")
        if value.startswith("cms_blogdev_session=")
    ]
    assert len(cookies) == 1
    assert "HttpOnly" in cookies[0]
    assert "SameSite=lax" in cookies[0]
    assert "Path=/" in cookies[0]


def assert_rest_error(response: httpx.Response, status_code: int, codigo: str) -> dict[str, object]:
    assert response.status_code == status_code
    detail = response.json()["detail"]
    assert detail["codigo"] == codigo
    assert isinstance(detail["mensaje"], str)
    return detail


def test_routing_errors_use_rest_contract_and_preserve_allow_header() -> None:
    async def scenario() -> None:
        async with await new_client() as client:
            missing_route = await client.get("/recurso-inexistente")
            detail = assert_rest_error(missing_route, 404, "RECURSO_NO_ENCONTRADO")
            assert detail["mensaje"] == "El recurso solicitado no existe."
            assert "recurso-inexistente" not in str(detail)

            unsupported_method = await client.get("/auth/login")
            detail = assert_rest_error(unsupported_method, 405, "METODO_NO_PERMITIDO")
            assert detail["mensaje"] == "El metodo HTTP no esta permitido para este recurso."
            assert unsupported_method.headers["allow"] == "POST"

    run(scenario())


def test_validation_errors_use_deterministic_field_object_and_hide_input(editorial_factory) -> None:
    create_user, _, ensure_template = editorial_factory
    user, password = create_user()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            missing_required = await client.post("/auth/login", json={}, headers={"Origin": ORIGIN})
            missing_fields = assert_rest_error(missing_required, 422, "VALIDACION_INVALIDA")["campos"]
            assert isinstance(missing_fields, dict)
            assert set(missing_fields) == {"email", "password"}

            invalid_type = await client.post(
                "/auth/login",
                json={"email": "invalid-email", "password": 123, "secreto": "no-exponer"},
                headers={"Origin": ORIGIN},
            )
            invalid_type_detail = assert_rest_error(invalid_type, 422, "VALIDACION_INVALIDA")
            assert isinstance(invalid_type_detail["campos"], dict)
            assert "no-exponer" not in str(invalid_type_detail)

            csrf = await authenticate(client, user.email, password)
            invalid_uuid = await client.get("/sitios/no-es-un-uuid")
            uuid_fields = assert_rest_error(invalid_uuid, 422, "VALIDACION_INVALIDA")["campos"]
            assert isinstance(uuid_fields, dict)
            assert set(uuid_fields) == {"path.id"}

            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            payload = {
                "revision_esperada": "uno",
                "estructura": {
                    "secciones": ["invalida"],
                    "tema": {"color_principal": "azul", "ancho_contenido_px": "ancho"},
                    "secreto": "no-exponer",
                },
            }
            first = await client.patch("/plantillas/estandar", json=payload, headers=headers)
            second = await client.patch("/plantillas/estandar", json=payload, headers=headers)
            first_detail = assert_rest_error(first, 422, "VALIDACION_INVALIDA")
            second_detail = assert_rest_error(second, 422, "VALIDACION_INVALIDA")
            fields = first_detail["campos"]
            assert isinstance(fields, dict)
            assert {"revision_esperada", "estructura.secciones.0", "estructura.tema.color_principal"} <= set(fields)
            assert first_detail == second_detail
            assert "no-exponer" not in str(first_detail)

    run(scenario())


def test_existing_resource_not_found_and_openapi_contracts(editorial_factory) -> None:
    create_user, _, _ = editorial_factory
    user, password = create_user()

    async def scenario() -> None:
        async with await new_client() as client:
            await authenticate(client, user.email, password)
            missing_resource = await client.get(f"/publicaciones/{uuid4()}/preview")
            detail = assert_rest_error(missing_resource, 404, "RECURSO_NO_ENCONTRADO")
            assert detail["mensaje"] == "La publicacion no existe."

    run(scenario())

    schema = app.openapi()
    components = schema["components"]["schemas"]
    validation_response = schema["paths"]["/categorias"]["post"]["responses"]["422"]
    assert validation_response["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/RestErrorResponse"
    }
    assert components["RestErrorDetail"]["properties"]["campos"]["anyOf"][0]["type"] == "object"

    category_create = components["CategoriaCreateRequest"]
    category_update = components["CategoriaUpdateRequest"]
    publication_update = components["PublicacionUpdateRequest"]
    assert set(category_create["required"]) == {"sitio_id", "nombre", "slug"}
    assert category_update["required"] == ["revision_esperada"]
    assert category_update["properties"]["nombre"]["type"] == "string"
    assert "anyOf" not in category_update["properties"]["nombre"]
    assert {item["type"] for item in category_update["properties"]["descripcion"]["anyOf"]} == {"string", "null"}
    assert {item["type"] for item in publication_update["properties"]["titulo"]["anyOf"]} == {"string", "null"}


def test_sites_and_standard_template_require_authentication(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    template_id = ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            assert (await client.get("/sitios")).status_code == 401
            csrf = await authenticate(client, user.email, password)
            sites = await client.get("/sitios")
            assert sites.status_code == 200
            assert any(item["sitio_id"] == str(site.sitio_id) for item in sites.json()["items"])
            detail = await client.get(f"/sitios/{site.sitio_id}")
            assert detail.status_code == 200
            assert detail.json()["revision_actual"] == 0
            plantilla = await client.get("/plantillas/estandar")
            assert plantilla.status_code == 200
            assert plantilla.json()["plantilla_id"] == str(template_id)
            assert csrf

    run(scenario())


def test_authenticated_editorial_responses_renew_session_cookie(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            sites = await client.get("/sitios")
            assert sites.status_code == 200
            assert_session_cookie_renewed(sites)
            categories = await client.get(f"/categorias?sitio_id={site.sitio_id}")
            assert categories.status_code == 200
            assert_session_cookie_renewed(categories)
            publications = await client.get(f"/publicaciones?sitio_id={site.sitio_id}")
            assert publications.status_code == 200
            assert_session_cookie_renewed(publications)
            template = await client.get("/plantillas/estandar")
            assert template.status_code == 200
            assert_session_cookie_renewed(template)
            category = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "Noticias", "slug": "noticias"},
                headers=headers,
            )
            assert category.status_code == 201
            assert_session_cookie_renewed(category)
            draft = await client.post(
                "/publicaciones",
                json={"sitio_id": str(site.sitio_id)},
                headers=headers,
            )
            assert draft.status_code == 201
            preview = await client.get(f"/publicaciones/{draft.json()['publicacion_id']}/preview")
            assert preview.status_code == 200
            assert_session_cookie_renewed(preview)

    run(scenario())


def test_category_crud_uses_csrf_origin_and_rest_errors(editorial_factory) -> None:
    create_user, create_site, _ = editorial_factory
    user, password = create_user()
    site = create_site()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            payload = {"sitio_id": str(site.sitio_id), "nombre": " Noticias ", "slug": "noticias"}
            assert (await client.post("/categorias", json=payload)).status_code == 403
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            created = await client.post("/categorias", json=payload, headers=headers)
            assert created.status_code == 201
            category = created.json()
            assert category["nombre"] == "Noticias"
            duplicate = await client.post("/categorias", json=payload, headers=headers)
            assert duplicate.status_code == 409
            assert duplicate.json()["detail"]["codigo"] == "RECURSO_DUPLICADO"
            listed = await client.get(f"/categorias?sitio_id={site.sitio_id}")
            assert listed.status_code == 200
            assert listed.json()["items"][0]["categoria_id"] == category["categoria_id"]
            detail = await client.get(f"/categorias/{category['categoria_id']}")
            assert detail.status_code == 200
            updated = await client.patch(
                f"/categorias/{category['categoria_id']}",
                json={"revision_esperada": 1, "descripcion": "Actualidad"},
                headers=headers,
            )
            assert updated.status_code == 200
            assert updated.json()["categoria"]["revision_categoria"] == 2
            stale = await client.patch(
                f"/categorias/{category['categoria_id']}",
                json={"revision_esperada": 1, "descripcion": "Otra"},
                headers=headers,
            )
            assert stale.status_code == 409
            assert stale.json()["detail"]["codigo"] == "REVISION_OBSOLETA"
            deleted = await client.delete(
                f"/categorias/{category['categoria_id']}?revision_esperada=2", headers=headers
            )
            assert deleted.status_code == 204

    run(scenario())


def test_category_public_update_creates_snapshot_and_disabled_site_is_blocked(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    disabled_site = create_site(editorial_habilitado=False)
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            category = (
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(site.sitio_id), "nombre": "Noticias", "slug": "noticias"},
                    headers=headers,
                )
            ).json()
            draft = (
                await client.post(
                    "/publicaciones",
                    json={
                        "sitio_id": str(site.sitio_id),
                        "titulo": "Articulo publico",
                        "slug": "articulo-publico",
                        "contenido": "<p>Contenido publico</p>",
                        "categoria_id": category["categoria_id"],
                    },
                    headers=headers,
                )
            ).json()
            assert (
                await client.post(
                    f"/publicaciones/{draft['publicacion_id']}/publicar",
                    json={"revision_esperada": 1},
                    headers=headers,
                )
            ).status_code == 200
            updated = await client.patch(
                f"/categorias/{category['categoria_id']}",
                json={"revision_esperada": 1, "descripcion": "Visible"},
                headers=headers,
            )
            assert updated.status_code == 200
            assert updated.json()["revision_sitio"] == 2
            blocked = await client.post(
                "/categorias",
                json={"sitio_id": str(disabled_site.sitio_id), "nombre": "Bloqueada", "slug": "bloqueada"},
                headers=headers,
            )
            assert blocked.status_code == 403
            assert blocked.json()["detail"]["codigo"] == "EDICION_DESHABILITADA"

    run(scenario())


def test_publication_lifecycle_filters_snapshots_and_rollback(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            category = (
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(site.sitio_id), "nombre": "Noticias", "slug": "noticias"},
                    headers=headers,
                )
            ).json()
            created = await client.post(
                "/publicaciones",
                json={"sitio_id": str(site.sitio_id), "titulo": "Borrador", "slug": "borrador"},
                headers=headers,
            )
            assert created.status_code == 201
            publication = created.json()
            listed = await client.get(f"/publicaciones?sitio_id={site.sitio_id}&estado=BORRADOR")
            assert listed.status_code == 200
            assert [item["publicacion_id"] for item in listed.json()["items"]] == [publication["publicacion_id"]]
            invalid_publish = await client.post(
                f"/publicaciones/{publication['publicacion_id']}/publicar",
                json={"revision_esperada": 1},
                headers=headers,
            )
            assert invalid_publish.status_code == 422
            assert invalid_publish.json()["detail"]["codigo"] == "VALIDACION_INVALIDA"
            unchanged = await client.get(f"/publicaciones/{publication['publicacion_id']}")
            assert unchanged.json()["estado"] == "BORRADOR"
            updated = await client.patch(
                f"/publicaciones/{publication['publicacion_id']}",
                json={
                    "revision_esperada": 1,
                    "titulo": "Articulo publicado",
                    "contenido": "<script>no</script><p>Texto publico</p>",
                    "categoria_id": category["categoria_id"],
                },
                headers=headers,
            )
            assert updated.status_code == 200
            published = await client.post(
                f"/publicaciones/{publication['publicacion_id']}/publicar",
                json={"revision_esperada": 2},
                headers=headers,
            )
            assert published.status_code == 200
            assert published.json()["revision_sitio"] == 1
            public_update = await client.patch(
                f"/publicaciones/{publication['publicacion_id']}",
                json={"revision_esperada": 3, "contenido": "<p>Actualizado</p>"},
                headers=headers,
            )
            assert public_update.status_code == 200
            assert public_update.json()["revision_sitio"] == 2
            slug_change = await client.patch(
                f"/publicaciones/{publication['publicacion_id']}",
                json={"revision_esperada": 4, "slug": "otro-slug"},
                headers=headers,
            )
            assert slug_change.status_code == 422
            archived = await client.post(
                f"/publicaciones/{publication['publicacion_id']}/archivar",
                json={"revision_esperada": 4},
                headers=headers,
            )
            assert archived.status_code == 200
            assert archived.json()["publicacion"]["estado"] == "ARCHIVADA"
            assert archived.json()["revision_sitio"] == 3
            terminal = await client.patch(
                f"/publicaciones/{publication['publicacion_id']}",
                json={"revision_esperada": 5, "titulo": "No permitido"},
                headers=headers,
            )
            assert terminal.status_code == 422
            assert terminal.json()["detail"]["codigo"] == "ESTADO_INVALIDO"

    run(scenario())


def test_template_update_propagates_to_existing_snapshots_and_noops(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    published_site = create_site()
    empty_snapshot_site = create_site()
    disabled_site = create_site(editorial_habilitado=False)
    no_revision_site = create_site()
    ensure_template()

    with Session(get_engine()) as session:
        with session.begin():
            disabled = session.get(Sitio, disabled_site.sitio_id)
            assert disabled is not None
            create_public_revision(session, disabled, motivo="fixture_inicial")

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            template_before = await client.get("/plantillas/estandar")
            initial_revision = template_before.json()["revision_plantilla"]
            category = (
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(published_site.sitio_id), "nombre": "Noticias", "slug": "noticias"},
                    headers=headers,
                )
            ).json()
            for site, slug in ((published_site, "visible"), (empty_snapshot_site, "vacio")):
                if site.sitio_id == empty_snapshot_site.sitio_id:
                    category_response = await client.post(
                        "/categorias",
                        json={"sitio_id": str(site.sitio_id), "nombre": "Archivo", "slug": "archivo"},
                        headers=headers,
                    )
                    category_id = category_response.json()["categoria_id"]
                else:
                    category_id = category["categoria_id"]
                publication = (
                    await client.post(
                        "/publicaciones",
                        json={
                            "sitio_id": str(site.sitio_id),
                            "titulo": f"Articulo {slug}",
                            "slug": slug,
                            "contenido": "<p>Contenido publico</p>",
                            "categoria_id": category_id,
                        },
                        headers=headers,
                    )
                ).json()
                published = await client.post(
                    f"/publicaciones/{publication['publicacion_id']}/publicar",
                    json={"revision_esperada": 1},
                    headers=headers,
                )
                assert published.status_code == 200
                if site.sitio_id == empty_snapshot_site.sitio_id:
                    assert (
                        await client.post(
                            f"/publicaciones/{publication['publicacion_id']}/archivar",
                            json={"revision_esperada": 2},
                            headers=headers,
                        )
                    ).status_code == 200

            structure = {
                "secciones": ["titulo", "contenido"],
                "tema": {"color_principal": "#123ABC", "ancho_contenido_px": 800},
            }
            response = await client.patch(
                "/plantillas/estandar",
                json={"revision_esperada": initial_revision, "estructura": structure},
                headers=headers,
            )
            assert response.status_code == 200
            body = response.json()
            assert body["plantilla"]["revision_plantilla"] == initial_revision + 1
            affected = {item["sitio_id"] for item in body["revisiones_sitio_afectadas"]}
            assert affected == {
                str(published_site.sitio_id),
                str(empty_snapshot_site.sitio_id),
                str(disabled_site.sitio_id),
            }
            assert str(no_revision_site.sitio_id) not in affected
            no_op = await client.patch(
                "/plantillas/estandar",
                json={"revision_esperada": initial_revision + 1, "estructura": structure},
                headers=headers,
            )
            assert no_op.status_code == 200
            assert no_op.json()["revisiones_sitio_afectadas"] == []
            stale = await client.patch(
                "/plantillas/estandar",
                json={"revision_esperada": initial_revision, "estructura": structure},
                headers=headers,
            )
            assert stale.status_code == 409
            assert stale.json()["detail"]["codigo"] == "REVISION_OBSOLETA"

    run(scenario())

    with Session(get_engine()) as session:
        for site_id in (published_site.sitio_id, empty_snapshot_site.sitio_id, disabled_site.sitio_id):
            site = session.get(Sitio, site_id)
            assert site is not None
            revision = session.get(RevisionSitio, (site_id, site.revision_actual))
            assert revision is not None
            assert revision.snapshot_publico["plantilla"]["estructura"]["tema"]["color_principal"] == "#123ABC"
            assert revision.checksum_snapshot == hashlib.sha256(
                canonicalize_snapshot(revision.snapshot_publico)
            ).hexdigest()


def test_template_update_validates_security_conflicts_and_rolls_back(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    blocked_site = create_site()
    ensure_template()
    with Session(get_engine()) as session:
        with session.begin():
            site = session.get(Sitio, blocked_site.sitio_id)
            assert site is not None
            create_public_revision(session, site, motivo="fixture_inicial")
            site.despliegue_bloqueado_por = uuid4()

    valid_structure = {
        "secciones": ["titulo", "contenido"],
        "tema": {"color_principal": "#ABCDEF", "ancho_contenido_px": 700},
    }

    async def scenario() -> None:
        async with await new_client() as client:
            assert (
                await client.patch(
                    "/plantillas/estandar",
                    json={"revision_esperada": 1, "estructura": valid_structure},
                    headers={"Origin": ORIGIN},
                )
            ).status_code == 401
            csrf = await authenticate(client, user.email, password)
            missing_origin = await client.patch(
                "/plantillas/estandar",
                json={"revision_esperada": 1, "estructura": valid_structure},
                headers={CSRF_HEADER_NAME: csrf},
            )
            assert missing_origin.status_code == 403
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            for structure in (
                {"secciones": ["contenido", "titulo"], "tema": valid_structure["tema"]},
                {"secciones": ["titulo", "contenido"], "tema": {"color_principal": "blue", "ancho_contenido_px": 700}},
                {"secciones": ["titulo", "contenido"], "tema": {"color_principal": "#ABCDEF", "ancho_contenido_px": 1001}},
                {"secciones": ["titulo", "contenido"], "tema": valid_structure["tema"], "extra": True},
                {"secciones": ["titulo", "contenido"], "tema": {"color_principal": None, "ancho_contenido_px": 700}},
            ):
                invalid = await client.patch(
                    "/plantillas/estandar",
                    json={"revision_esperada": 1, "estructura": structure},
                    headers=headers,
                )
                assert invalid.status_code == 422
                assert invalid.json()["detail"]["codigo"] == "VALIDACION_INVALIDA"
            blocked = await client.patch(
                "/plantillas/estandar",
                json={"revision_esperada": 1, "estructura": valid_structure},
                headers=headers,
            )
            assert blocked.status_code == 409
            assert blocked.json()["detail"]["codigo"] == "DESPLIEGUE_EN_CURSO"

    run(scenario())

    with Session(get_engine()) as session:
        template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
        site = session.get(Sitio, blocked_site.sitio_id)
        assert template is not None
        assert site is not None
        assert template.estructura == STANDARD_TEMPLATE_STRUCTURE
        assert template.revision_plantilla == 1
        assert site.revision_actual == 1


def test_template_update_rolls_back_if_a_site_revision_fails(editorial_factory, monkeypatch) -> None:
    _, create_site, ensure_template = editorial_factory
    first_site = create_site()
    second_site = create_site()
    ensure_template()
    with Session(get_engine()) as session:
        with session.begin():
            for site_id in (first_site.sitio_id, second_site.sitio_id):
                site = session.get(Sitio, site_id)
                assert site is not None
                create_public_revision(session, site, motivo="fixture_inicial")

    original_create_revision = plantillas_service.create_public_revision
    calls = 0

    def fail_on_second_revision(session: Session, site: Sitio, *, motivo: str):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValidationError("Fallo inducido de snapshot.")
        return original_create_revision(session, site, motivo=motivo)

    monkeypatch.setattr(plantillas_service, "create_public_revision", fail_on_second_revision)
    with Session(get_engine()) as session:
        with pytest.raises(ValidationError):
            with session.begin():
                update_standard_template(
                    session,
                    revision_esperada=1,
                    estructura={
                        "secciones": ["titulo", "contenido"],
                        "tema": {"color_principal": "#654321", "ancho_contenido_px": 800},
                    },
                )

    with Session(get_engine()) as session:
        template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
        first = session.get(Sitio, first_site.sitio_id)
        second = session.get(Sitio, second_site.sitio_id)
        assert template is not None
        assert first is not None
        assert second is not None
        assert template.estructura == STANDARD_TEMPLATE_STRUCTURE
        assert template.revision_plantilla == 1
        assert first.revision_actual == 1
        assert second.revision_actual == 1


def test_publication_preview_renders_sanitized_content_without_side_effects(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            assert (await client.get(f"/publicaciones/{uuid4()}/preview")).status_code == 401
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            category = (
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(site.sitio_id), "nombre": "Noticias", "slug": "noticias"},
                    headers=headers,
                )
            ).json()
            draft = (
                await client.post(
                    "/publicaciones",
                    json={
                        "sitio_id": str(site.sitio_id),
                        "titulo": "Titulo <peligroso>",
                        "slug": "preview",
                        "categoria_id": category["categoria_id"],
                        "contenido": (
                            '<script>alert(1)</script><p onclick="alert(2)">Seguro '
                            '<a href="javascript:alert(3)">enlace</a></p>'
                        ),
                    },
                    headers=headers,
                )
            ).json()
            with Session(get_engine()) as session:
                before = (
                    session.scalar(select(func.count()).select_from(RevisionSitio)),
                    session.scalar(select(func.count()).select_from(SolicitudConstruccion)),
                    session.scalar(select(func.count()).select_from(OrdenDespliegue)),
                    session.scalar(select(func.count()).select_from(EntregaPendiente)),
                )
            preview = await client.get(f"/publicaciones/{draft['publicacion_id']}/preview")
            assert preview.status_code == 200
            assert preview.headers["content-type"].startswith("text/html; charset=utf-8")
            assert preview.headers["cache-control"] == "no-store, private"
            assert preview.headers["pragma"] == "no-cache"
            assert preview.headers["x-content-type-options"] == "nosniff"
            assert preview.headers["referrer-policy"] == "no-referrer"
            assert preview.headers["content-security-policy"] == (
                "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
                "script-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'"
            )
            html = preview.text
            assert "Titulo &lt;peligroso&gt;" in html
            assert "<script" not in html
            assert "onclick=" not in html
            assert "javascript:" not in html
            assert "Seguro <a>enlace</a>" in html
            assert "color: #A86F7A" in html
            assert "max-width: 760px" in html
            assert html.index("<h1>") < html.index("<article>")
            with Session(get_engine()) as session:
                after = (
                    session.scalar(select(func.count()).select_from(RevisionSitio)),
                    session.scalar(select(func.count()).select_from(SolicitudConstruccion)),
                    session.scalar(select(func.count()).select_from(OrdenDespliegue)),
                    session.scalar(select(func.count()).select_from(EntregaPendiente)),
                )
            assert after == before
            assert (await client.get(f"/publicaciones/{uuid4()}/preview")).status_code == 404
            assert (await client.get("/publicaciones/no-es-uuid/preview")).status_code == 422

    run(scenario())


def test_publication_preview_supports_incomplete_published_and_archived_states(editorial_factory) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            incomplete = (
                await client.post(
                    "/publicaciones",
                    json={"sitio_id": str(site.sitio_id), "contenido": ""},
                    headers=headers,
                )
            ).json()
            incomplete_preview = await client.get(f"/publicaciones/{incomplete['publicacion_id']}/preview")
            assert incomplete_preview.status_code == 200
            assert "Sin título" in incomplete_preview.text
            assert "Sin contenido" in incomplete_preview.text

            category = (
                await client.post(
                    "/categorias",
                    json={"sitio_id": str(site.sitio_id), "nombre": "Actualidad", "slug": "actualidad"},
                    headers=headers,
                )
            ).json()
            publication = (
                await client.post(
                    "/publicaciones",
                    json={
                        "sitio_id": str(site.sitio_id),
                        "titulo": "Articulo visible",
                        "slug": "articulo-visible",
                        "contenido": "<p>Contenido publicado</p>",
                        "categoria_id": category["categoria_id"],
                    },
                    headers=headers,
                )
            ).json()
            assert (
                await client.post(
                    f"/publicaciones/{publication['publicacion_id']}/publicar",
                    json={"revision_esperada": 1},
                    headers=headers,
                )
            ).status_code == 200
            published_preview = await client.get(f"/publicaciones/{publication['publicacion_id']}/preview")
            assert published_preview.status_code == 200
            assert "Contenido publicado" in published_preview.text
            assert "Publicación archivada" not in published_preview.text
            assert (
                await client.post(
                    f"/publicaciones/{publication['publicacion_id']}/archivar",
                    json={"revision_esperada": 2},
                    headers=headers,
                )
            ).status_code == 200
            archived_preview = await client.get(f"/publicaciones/{publication['publicacion_id']}/preview")
            assert archived_preview.status_code == 200
            assert "Publicación archivada" in archived_preview.text

    run(scenario())


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            {"nombre": "Noticias", "slug": "noticias"},
            {"nombre": "Actualidad", "slug": "noticias"},
        ),
        (
            {"nombre": "Noticias", "slug": "noticias"},
            {"nombre": " noticias ", "slug": "actualidad"},
        ),
    ],
)
def test_concurrent_category_uniqueness_returns_rest_conflict(
    editorial_factory, monkeypatch, first, second
) -> None:
    create_user, create_site, _ = editorial_factory
    user, password = create_user()
    site = create_site()
    first_flushed = threading.Event()
    second_prechecked = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    call_lock = threading.Lock()
    create_calls = 0
    unique_checks = 0
    original_create = editorial_routes.create_category
    original_unique_check = categorias_service._ensure_unique_values

    def hold_first_after_flush(*args, **kwargs):
        nonlocal create_calls
        category = original_create(*args, **kwargs)
        with call_lock:
            create_calls += 1
            is_first = create_calls == 1
        if is_first:
            first_flushed.set()
            assert release_first.wait(timeout=10)
        return category

    def pause_second_after_precheck(*args, **kwargs):
        nonlocal unique_checks
        original_unique_check(*args, **kwargs)
        with call_lock:
            unique_checks += 1
            is_second = unique_checks == 2
        if is_second:
            second_prechecked.set()
            assert release_second.wait(timeout=10)

    monkeypatch.setattr(editorial_routes, "create_category", hold_first_after_flush)
    monkeypatch.setattr(categorias_service, "_ensure_unique_values", pause_second_after_precheck)

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            first_task = asyncio.create_task(
                client.post("/categorias", json={"sitio_id": str(site.sitio_id), **first}, headers=headers)
            )
            assert await asyncio.to_thread(first_flushed.wait, 10)
            second_task = asyncio.create_task(
                client.post("/categorias", json={"sitio_id": str(site.sitio_id), **second}, headers=headers)
            )
            assert await asyncio.to_thread(second_prechecked.wait, 10)
            release_first.set()
            first_response = await first_task
            release_second.set()
            second_response = await second_task
            assert first_response.status_code == 201
            assert second_response.status_code == 409
            assert second_response.json()["detail"] == {
                "codigo": "RECURSO_DUPLICADO",
                "mensaje": "Ya existe un recurso con esos datos.",
            }

    run(scenario())
    with Session(get_engine()) as session:
        assert session.scalar(
            select(func.count()).select_from(Categoria).where(Categoria.sitio_id == site.sitio_id)
        ) == 1


def test_concurrent_publication_slug_returns_rest_conflict(editorial_factory, monkeypatch) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    ensure_template()
    first_flushed = threading.Event()
    second_prechecked = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    call_lock = threading.Lock()
    draft_calls = 0
    unique_checks = 0
    original_create = editorial_routes.create_draft
    original_unique_check = publicaciones_service._ensure_unique_slug

    def hold_first_after_flush(*args, **kwargs):
        nonlocal draft_calls
        publication = original_create(*args, **kwargs)
        with call_lock:
            draft_calls += 1
            is_first = draft_calls == 1
        if is_first:
            first_flushed.set()
            assert release_first.wait(timeout=10)
        return publication

    def pause_second_after_precheck(*args, **kwargs):
        nonlocal unique_checks
        original_unique_check(*args, **kwargs)
        with call_lock:
            unique_checks += 1
            is_second = unique_checks == 2
        if is_second:
            second_prechecked.set()
            assert release_second.wait(timeout=10)

    monkeypatch.setattr(editorial_routes, "create_draft", hold_first_after_flush)
    monkeypatch.setattr(publicaciones_service, "_ensure_unique_slug", pause_second_after_precheck)

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            payload = {"sitio_id": str(site.sitio_id), "slug": "slug-concurrente"}
            first_task = asyncio.create_task(client.post("/publicaciones", json=payload, headers=headers))
            assert await asyncio.to_thread(first_flushed.wait, 10)
            second_task = asyncio.create_task(client.post("/publicaciones", json=payload, headers=headers))
            assert await asyncio.to_thread(second_prechecked.wait, 10)
            release_first.set()
            first_response = await first_task
            release_second.set()
            second_response = await second_task
            assert first_response.status_code == 201
            assert second_response.status_code == 409
            assert second_response.json()["detail"]["codigo"] == "RECURSO_DUPLICADO"

    run(scenario())
    with Session(get_engine()) as session:
        assert session.scalar(
            select(func.count()).select_from(Publicacion).where(Publicacion.sitio_id == site.sitio_id)
        ) == 1


def test_concurrent_category_reference_returns_rest_conflict(editorial_factory, monkeypatch) -> None:
    create_user, create_site, ensure_template = editorial_factory
    user, password = create_user()
    site = create_site()
    ensure_template()
    with Session(get_engine()) as session:
        with session.begin():
            category = Categoria(
                sitio_id=site.sitio_id,
                nombre="Noticias",
                nombre_normalizado="noticias",
                slug="noticias",
            )
            session.add(category)
            session.flush()
            category_id = category.categoria_id

    delete_flushed = threading.Event()
    publication_prevalidated = threading.Event()
    release_delete = threading.Event()
    release_publication = threading.Event()
    original_delete = editorial_routes.delete_category
    original_validate = publicaciones_service._validate_category

    def hold_delete_after_flush(*args, **kwargs):
        original_delete(*args, **kwargs)
        delete_flushed.set()
        assert release_delete.wait(timeout=10)

    def pause_publication_after_validation(*args, **kwargs):
        original_validate(*args, **kwargs)
        publication_prevalidated.set()
        assert release_publication.wait(timeout=10)

    monkeypatch.setattr(editorial_routes, "delete_category", hold_delete_after_flush)
    monkeypatch.setattr(publicaciones_service, "_validate_category", pause_publication_after_validation)

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}
            delete_task = asyncio.create_task(
                client.delete(f"/categorias/{category_id}?revision_esperada=1", headers=headers)
            )
            assert await asyncio.to_thread(delete_flushed.wait, 10)
            publication_task = asyncio.create_task(
                client.post(
                    "/publicaciones",
                    json={"sitio_id": str(site.sitio_id), "categoria_id": str(category_id)},
                    headers=headers,
                )
            )
            assert await asyncio.to_thread(publication_prevalidated.wait, 10)
            release_delete.set()
            deleted = await delete_task
            release_publication.set()
            publication = await publication_task
            assert deleted.status_code == 204
            assert publication.status_code == 409
            assert publication.json()["detail"] == {
                "codigo": "ESTADO_INVALIDO",
                "mensaje": "No se puede eliminar una categoria referenciada por publicaciones.",
            }

    run(scenario())
    with Session(get_engine()) as session:
        assert session.get(Categoria, category_id) is None
        assert session.scalar(
            select(func.count()).select_from(Publicacion).where(Publicacion.sitio_id == site.sitio_id)
        ) == 0
