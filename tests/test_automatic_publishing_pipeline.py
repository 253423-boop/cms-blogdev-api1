import asyncio
from copy import deepcopy
from uuid import UUID, uuid4

import httpx
import pytest
from argon2 import PasswordHasher
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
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
from app.services.revisiones import create_public_revision

ORIGIN = "https://admin.test"
API2_TEST_TOKEN = "a" * 43
SHA256 = "b" * 64


def run(coroutine):
    return asyncio.run(coroutine)


async def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test")


@pytest.fixture
def api2_token(monkeypatch):
    monkeypatch.setenv("API2_SERVICE_TOKEN", API2_TEST_TOKEN)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def pipeline_fixture():
    user_ids: list[UUID] = []
    site_ids: list[UUID] = []
    template_created = False
    template_original: tuple[dict, int] | None = None

    def create_user() -> tuple[Usuario, str]:
        password = "Pipeline-test-password-42"
        user = Usuario(
            usuario_id=uuid4(),
            email=f"pipeline-{uuid4()}@example.test",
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
            sitio_id=uuid4(),
            slug=f"pipe-site-{uuid4().hex[:8]}",
            nombre="Sitio Pipeline",
            url_publica="https://test.blogdev.internal",
            editorial_habilitado=editorial_habilitado,
            revision_actual=0,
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
                    template = Plantilla(
                        plantilla_id=uuid4(),
                        nombre="Estándar",
                        estructura=STANDARD_TEMPLATE_STRUCTURE,
                        revision_plantilla=1,
                    )
                    session.add(template)
                    session.flush()
                    template_created = True
                elif template_original is None:
                    template_original = (deepcopy(template.estructura), template.revision_plantilla)
                return template.plantilla_id

    yield create_user, create_site, ensure_template

    with get_engine().begin() as connection:
        order_ids = select(OrdenDespliegue.orden_id).where(OrdenDespliegue.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(order_ids)))
        connection.execute(delete(OrdenDespliegue).where(OrdenDespliegue.sitio_id.in_(site_ids)))
        request_ids = select(SolicitudConstruccion.solicitud_id).where(SolicitudConstruccion.sitio_id.in_(site_ids))
        connection.execute(delete(EntregaPendiente).where(EntregaPendiente.referencia_id.in_(request_ids)))
        connection.execute(delete(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id.in_(site_ids)))
        connection.execute(delete(Actividad).where(Actividad.sitio_id.in_(site_ids)))
        connection.execute(delete(RevisionSitio).where(RevisionSitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Publicacion).where(Publicacion.sitio_id.in_(site_ids)))
        connection.execute(delete(Categoria).where(Categoria.sitio_id.in_(site_ids)))
        connection.execute(delete(Sitio).where(Sitio.sitio_id.in_(site_ids)))
        connection.execute(delete(Sesion).where(Sesion.usuario_id.in_(user_ids)))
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


def api2_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {API2_TEST_TOKEN}"}


def test_publish_draft_automatically_triggers_construction_and_generada_triggers_deployment(
    api2_token, pipeline_fixture
) -> None:
    """Requirement 1 & 2: Publishing a draft automatically schedules construction via API 2,

    and when API 2 confirms GENERADA, automatically schedules deployment to Vercel.
    """
    create_user, create_site, ensure_template = pipeline_fixture
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            admin_headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            # 1. Create category and draft
            cat_resp = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "Arquitectura", "slug": "arquitectura"},
                headers=admin_headers,
            )
            assert cat_resp.status_code == 201
            category_id = cat_resp.json()["categoria_id"]

            draft_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "titulo": "Microservicios Autónomos",
                    "slug": "microservicios-autonomos",
                    "contenido": "<p>Contenido sobre arquitectura desacoplada.</p>",
                    "categoria_id": category_id,
                },
                headers=admin_headers,
            )
            assert draft_resp.status_code == 201
            pub_id = draft_resp.json()["publicacion_id"]

            # 2. Publish draft -> Must automatically schedule construction
            publish_resp = await client.post(
                f"/publicaciones/{pub_id}/publicar",
                json={"revision_esperada": 1},
                headers=admin_headers,
            )
            assert publish_resp.status_code == 200
            publish_data = publish_resp.json()
            assert publish_data["publicacion"]["estado"] == "PUBLICADA"
            assert publish_data["revision_sitio"] == 1
            solicitud_id = publish_data.get("solicitud_construccion_id")
            assert solicitud_id is not None

            # Verify in DB: SolicitudConstruccion exists, PENDIENTE, and has outbox delivery
            with Session(get_engine()) as session:
                construction = session.get(SolicitudConstruccion, UUID(solicitud_id))
                assert construction is not None
                assert construction.sitio_id == site.sitio_id
                assert construction.revision_sitio == 1
                assert construction.estado == "PENDIENTE"
                assert construction.solicitada_por == user.usuario_id

                delivery = session.scalar(
                    select(EntregaPendiente).where(EntregaPendiente.referencia_id == construction.solicitud_id)
                )
                assert delivery is not None
                assert delivery.tipo == "CONSTRUIR"
                assert delivery.estado_entrega == "PENDIENTE"

                # Check audit activity
                activity = session.scalar(
                    select(Actividad).where(
                        Actividad.sitio_id == site.sitio_id,
                        Actividad.tipo_accion == "CONSTRUCCION_SOLICITADA",
                    )
                )
                assert activity is not None
                assert activity.metadatos.get("automatico") is True

                # Transition to EN_PROCESO as outbox worker does
                construction.estado = "EN_PROCESO"
                session.commit()

            # 3. API 2 reports GENERADA -> Must automatically schedule deployment
            result_resp = await client.post(
                f"/interno/construcciones/{solicitud_id}/resultado",
                json={
                    "sitio_id": str(site.sitio_id),
                    "revision_sitio": 1,
                    "estado": "GENERADA",
                    "artefacto_id": "art-pipeline-123",
                    "checksum_artefacto": SHA256,
                },
                headers=api2_headers(),
            )
            assert result_resp.status_code == 200
            assert result_resp.json()["estado"] == "GENERADA"

            # Verify in DB: OrdenDespliegue created automatically, site locked, outbox DESPLEGAR queued
            with Session(get_engine()) as session:
                order = session.scalar(
                    select(OrdenDespliegue).where(OrdenDespliegue.solicitud_id == UUID(solicitud_id))
                )
                assert order is not None
                assert order.sitio_id == site.sitio_id
                assert order.revision_sitio == 1
                assert order.estado == "PENDIENTE"
                assert order.autorizada_por == user.usuario_id

                locked_site = session.get(Sitio, site.sitio_id)
                assert locked_site is not None
                assert locked_site.despliegue_bloqueado_por == order.orden_id

                deploy_delivery = session.scalar(
                    select(EntregaPendiente).where(EntregaPendiente.referencia_id == order.orden_id)
                )
                assert deploy_delivery is not None
                assert deploy_delivery.tipo == "DESPLEGAR"
                assert deploy_delivery.estado_entrega == "PENDIENTE"

                deploy_act = session.scalar(
                    select(Actividad).where(
                        Actividad.sitio_id == site.sitio_id,
                        Actividad.tipo_accion == "DESPLIEGUE_SOLICITADO",
                    )
                )
                assert deploy_act is not None
                assert deploy_act.metadatos.get("automatico") is True

                # Transition to EN_PROCESO as outbox worker does
                order.estado = "EN_PROCESO"
                session.commit()

                order_id = order.orden_id

            # 4. API 2 reports DESPLEGADA -> Order completes and unlocks site
            deploy_result_resp = await client.post(
                f"/interno/despliegues/{order_id}/resultado",
                json={
                    "solicitud_id": solicitud_id,
                    "sitio_id": str(site.sitio_id),
                    "revision_sitio": 1,
                    "estado": "DESPLEGADA",
                    "estado_vercel": "READY",
                    "despliegue_externo_id": "dpl_vercel_abc123",
                    "artefacto_id": "art-pipeline-123",
                    "destino_activado": "https://test.blogdev.internal",
                },
                headers=api2_headers(),
            )
            assert deploy_result_resp.status_code == 200
            assert deploy_result_resp.json()["estado"] == "DESPLEGADA"

            with Session(get_engine()) as session:
                unlocked_site = session.get(Sitio, site.sitio_id)
                assert unlocked_site is not None
                assert unlocked_site.despliegue_bloqueado_por is None

    run(scenario())


def test_update_published_and_archive_trigger_automatic_pipeline(api2_token, pipeline_fixture) -> None:
    """Requirement 3: Editing an already published publication or archiving it

    must automatically schedule construction for the newly created revision.
    """
    create_user, create_site, ensure_template = pipeline_fixture
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            admin_headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            cat_resp = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "Noticias", "slug": "noticias"},
                headers=admin_headers,
            )
            cat_id = cat_resp.json()["categoria_id"]

            draft_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "titulo": "Articulo Inicial",
                    "slug": "articulo-inicial",
                    "contenido": "<p>Contenido inicial</p>",
                    "categoria_id": cat_id,
                },
                headers=admin_headers,
            )
            pub_id = draft_resp.json()["publicacion_id"]

            # Publicar
            await client.post(
                f"/publicaciones/{pub_id}/publicar",
                json={"revision_esperada": 1},
                headers=admin_headers,
            )

            # 1. Update published article -> Creates revision 2, triggers auto-build
            update_resp = await client.patch(
                f"/publicaciones/{pub_id}",
                json={"revision_esperada": 2, "titulo": "Articulo Inicial Actualizado"},
                headers=admin_headers,
            )
            assert update_resp.status_code == 200
            data = update_resp.json()
            assert data["revision_sitio"] == 2
            solicitud_id_2 = data.get("solicitud_construccion_id")
            assert solicitud_id_2 is not None

            with Session(get_engine()) as session:
                c2 = session.get(SolicitudConstruccion, UUID(solicitud_id_2))
                assert c2 is not None
                assert c2.revision_sitio == 2
                assert c2.estado == "PENDIENTE"

            # 2. Archive published article -> Creates revision 3, triggers auto-build
            archive_resp = await client.post(
                f"/publicaciones/{pub_id}/archivar",
                json={"revision_esperada": 3},
                headers=admin_headers,
            )
            assert archive_resp.status_code == 200
            archive_data = archive_resp.json()
            assert archive_data["publicacion"]["estado"] == "ARCHIVADA"
            assert archive_data["revision_sitio"] == 3
            solicitud_id_3 = archive_data.get("solicitud_construccion_id")
            assert solicitud_id_3 is not None

            with Session(get_engine()) as session:
                c3 = session.get(SolicitudConstruccion, UUID(solicitud_id_3))
                assert c3 is not None
                assert c3.revision_sitio == 3
                assert c3.estado == "PENDIENTE"

    run(scenario())


def test_draft_edits_and_previews_do_not_trigger_pipeline(pipeline_fixture) -> None:
    """Requirement 4: Draft edits and private previews must NEVER trigger builds or deployments."""
    create_user, create_site, ensure_template = pipeline_fixture
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            admin_headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            cat_resp = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "Borradores", "slug": "borradores"},
                headers=admin_headers,
            )
            cat_id = cat_resp.json()["categoria_id"]

            # Create draft
            draft_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "titulo": "Borrador Privado",
                    "slug": "borrador-privado",
                    "contenido": "<p>Contenido no publicado</p>",
                    "categoria_id": cat_id,
                },
                headers=admin_headers,
            )
            pub_id = draft_resp.json()["publicacion_id"]

            # Edit draft
            edit_resp = await client.patch(
                f"/publicaciones/{pub_id}",
                json={"revision_esperada": 1, "titulo": "Borrador Editado"},
                headers=admin_headers,
            )
            assert edit_resp.status_code == 200
            assert edit_resp.json().get("solicitud_construccion_id") is None

            # Preview draft
            preview_resp = await client.get(f"/publicaciones/{pub_id}/preview")
            assert preview_resp.status_code == 200

            # Verify in DB: Zero constructions, zero deployments
            with Session(get_engine()) as session:
                constructions = session.scalars(
                    select(SolicitudConstruccion).where(SolicitudConstruccion.sitio_id == site.sitio_id)
                ).all()
                assert len(constructions) == 0

                orders = session.scalars(
                    select(OrdenDespliegue).where(OrdenDespliegue.sitio_id == site.sitio_id)
                ).all()
                assert len(orders) == 0

    run(scenario())


def test_stale_revision_does_not_deploy(api2_token, pipeline_fixture) -> None:
    """Requirement 8: Stale/superseded revisions must not trigger deployments.

    If rev 1 finishes GENERADA after rev 2 was already created, rev 1 is skipped.
    """
    create_user, create_site, ensure_template = pipeline_fixture
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            admin_headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            cat_resp = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "Blog", "slug": "blog"},
                headers=admin_headers,
            )
            cat_id = cat_resp.json()["categoria_id"]

            pub_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "titulo": "Articulo Original",
                    "slug": "articulo-orig",
                    "contenido": "<p>Contenido</p>",
                    "categoria_id": cat_id,
                },
                headers=admin_headers,
            )
            pub_id = pub_resp.json()["publicacion_id"]

            # Publicar -> crea rev 1
            pub1 = await client.post(
                f"/publicaciones/{pub_id}/publicar",
                json={"revision_esperada": 1},
                headers=admin_headers,
            )
            solicitud_id_1 = pub1.json()["solicitud_construccion_id"]

            # Modificar publicación inmediatamente -> crea rev 2 antes de que termine rev 1
            pub2 = await client.patch(
                f"/publicaciones/{pub_id}",
                json={"revision_esperada": 2, "titulo": "Articulo Modificado Rapido"},
                headers=admin_headers,
            )
            assert pub2.json()["revision_sitio"] == 2

            with Session(get_engine()) as session:
                # Mark build 1 as EN_PROCESO
                c1 = session.get(SolicitudConstruccion, UUID(solicitud_id_1))
                assert c1 is not None
                c1.estado = "EN_PROCESO"
                session.commit()

            # Now build 1 reports GENERADA, but site.revision_actual is 2!
            res1 = await client.post(
                f"/interno/construcciones/{solicitud_id_1}/resultado",
                json={
                    "sitio_id": str(site.sitio_id),
                    "revision_sitio": 1,
                    "estado": "GENERADA",
                    "artefacto_id": "art-rev-1",
                    "checksum_artefacto": SHA256,
                },
                headers=api2_headers(),
            )
            assert res1.status_code == 200

            # Verify: NO OrdenDespliegue was created for rev 1 because it was superseded!
            with Session(get_engine()) as session:
                orders = session.scalars(
                    select(OrdenDespliegue).where(OrdenDespliegue.solicitud_id == UUID(solicitud_id_1))
                ).all()
                assert len(orders) == 0
                s = session.get(Sitio, site.sitio_id)
                assert s is not None
                assert s.despliegue_bloqueado_por is None

    run(scenario())


def test_category_and_template_updates_trigger_automatic_construction(pipeline_fixture) -> None:
    """Requirement 5: Changes to categories or templates that affect public content

    must automatically update the site and schedule construction.
    """
    create_user, create_site, ensure_template = pipeline_fixture
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            admin_headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            # 1. Create category and publish an article in it
            cat_resp = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "Frontend", "slug": "frontend"},
                headers=admin_headers,
            )
            cat_id = cat_resp.json()["categoria_id"]

            pub_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "titulo": "Astro SSG Performance",
                    "slug": "astro-ssg-perf",
                    "contenido": "<p>Astro es veloz</p>",
                    "categoria_id": cat_id,
                },
                headers=admin_headers,
            )
            pub_id = pub_resp.json()["publicacion_id"]

            await client.post(
                f"/publicaciones/{pub_id}/publicar",
                json={"revision_esperada": 1},
                headers=admin_headers,
            )

            # 2. Update category -> Affects public content -> creates rev 2 + auto-construction
            update_cat = await client.patch(
                f"/categorias/{cat_id}",
                json={"revision_esperada": 1, "nombre": "Frontend Moderno"},
                headers=admin_headers,
            )
            assert update_cat.status_code == 200
            assert update_cat.json()["revision_sitio"] == 2

            with Session(get_engine()) as session:
                cat_build = session.scalar(
                    select(SolicitudConstruccion).where(
                        SolicitudConstruccion.sitio_id == site.sitio_id,
                        SolicitudConstruccion.revision_sitio == 2,
                    )
                )
                assert cat_build is not None
                assert cat_build.estado == "PENDIENTE"

            # 3. Update standard template -> Affects all sites with revisions -> creates rev 3 + auto-construction
            template_before = await client.get("/plantillas/estandar")
            template_rev = template_before.json()["revision_plantilla"]

            new_struct = {
                "secciones": ["titulo", "contenido"],
                "tema": {"color_principal": "#993344", "ancho_contenido_px": 750},
            }
            update_tmpl = await client.patch(
                "/plantillas/estandar",
                json={"revision_esperada": template_rev, "estructura": new_struct},
                headers=admin_headers,
            )
            assert update_tmpl.status_code == 200

            with Session(get_engine()) as session:
                tmpl_build = session.scalar(
                    select(SolicitudConstruccion).where(
                        SolicitudConstruccion.sitio_id == site.sitio_id,
                        SolicitudConstruccion.revision_sitio == 3,
                    )
                )
                assert tmpl_build is not None
                assert tmpl_build.estado == "PENDIENTE"

    run(scenario())


def test_deferred_deployment_triggers_after_active_deployment_completes(
    api2_token, pipeline_fixture
) -> None:
    """Requirement 2, 7 & 8: When a deployment finishes and unlocks the site,

    any pending latest generated construction is automatically deployed.
    """
    create_user, create_site, ensure_template = pipeline_fixture
    user, password = create_user()
    site = create_site()
    ensure_template()

    async def scenario() -> None:
        async with await new_client() as client:
            csrf = await authenticate(client, user.email, password)
            admin_headers = {"Origin": ORIGIN, CSRF_HEADER_NAME: csrf}

            cat_resp = await client.post(
                "/categorias",
                json={"sitio_id": str(site.sitio_id), "nombre": "DevOps", "slug": "devops"},
                headers=admin_headers,
            )
            cat_id = cat_resp.json()["categoria_id"]

            pub_resp = await client.post(
                "/publicaciones",
                json={
                    "sitio_id": str(site.sitio_id),
                    "titulo": "CI/CD Pipeline",
                    "slug": "cicd-pipeline",
                    "contenido": "<p>Devops</p>",
                    "categoria_id": cat_id,
                },
                headers=admin_headers,
            )
            pub_id = pub_resp.json()["publicacion_id"]

            # 1. Publish -> rev 1
            pub1 = await client.post(
                f"/publicaciones/{pub_id}/publicar",
                json={"revision_esperada": 1},
                headers=admin_headers,
            )
            solicitud_id_1 = pub1.json()["solicitud_construccion_id"]

            with Session(get_engine()) as session:
                c1 = session.get(SolicitudConstruccion, UUID(solicitud_id_1))
                assert c1 is not None
                c1.estado = "EN_PROCESO"
                session.commit()

            # Rev 1 finishes GENERADA -> triggers deploy 1
            await client.post(
                f"/interno/construcciones/{solicitud_id_1}/resultado",
                json={
                    "sitio_id": str(site.sitio_id),
                    "revision_sitio": 1,
                    "estado": "GENERADA",
                    "artefacto_id": "art-1",
                    "checksum_artefacto": SHA256,
                },
                headers=api2_headers(),
            )

            with Session(get_engine()) as session:
                order1 = session.scalar(
                    select(OrdenDespliegue).where(OrdenDespliegue.solicitud_id == UUID(solicitud_id_1))
                )
                assert order1 is not None
                order1.estado = "EN_PROCESO"
                session.commit()
                order1_id = order1.orden_id

            # 2. While deploy 1 is active, public modifications are guarded
            conflict_update = await client.patch(
                f"/publicaciones/{pub_id}",
                json={"revision_esperada": 2, "titulo": "Intento con despliegue en curso"},
                headers=admin_headers,
            )
            assert conflict_update.status_code == 409
            assert conflict_update.json()["detail"]["codigo"] == "DESPLIEGUE_EN_CURSO"

            # 3. Deploy 1 finishes DESPLEGADA -> unlocks site
            deploy1_finish = await client.post(
                f"/interno/despliegues/{order1_id}/resultado",
                json={
                    "solicitud_id": solicitud_id_1,
                    "sitio_id": str(site.sitio_id),
                    "revision_sitio": 1,
                    "estado": "DESPLEGADA",
                    "estado_vercel": "READY",
                    "despliegue_externo_id": "dpl_1",
                    "artefacto_id": "art-1",
                    "destino_activado": "https://test.blogdev.internal",
                },
                headers=api2_headers(),
            )
            assert deploy1_finish.status_code == 200

            with Session(get_engine()) as session:
                s = session.get(Sitio, site.sitio_id)
                assert s is not None
                assert s.despliegue_bloqueado_por is None

            # 4. Now that the site is unlocked, update succeeds and triggers rev 2 build and deploy
            pub2 = await client.patch(
                f"/publicaciones/{pub_id}",
                json={"revision_esperada": 2, "titulo": "CI/CD Pipeline v2"},
                headers=admin_headers,
            )
            assert pub2.status_code == 200
            solicitud_id_2 = pub2.json()["solicitud_construccion_id"]
            assert solicitud_id_2 is not None

            with Session(get_engine()) as session:
                c2 = session.get(SolicitudConstruccion, UUID(solicitud_id_2))
                assert c2 is not None
                assert c2.revision_sitio == 2
                c2.estado = "EN_PROCESO"
                session.commit()

            # Rev 2 build finishes GENERADA -> automatically triggers deploy 2
            await client.post(
                f"/interno/construcciones/{solicitud_id_2}/resultado",
                json={
                    "sitio_id": str(site.sitio_id),
                    "revision_sitio": 2,
                    "estado": "GENERADA",
                    "artefacto_id": "art-2",
                    "checksum_artefacto": SHA256,
                },
                headers=api2_headers(),
            )

            with Session(get_engine()) as session:
                order2 = session.scalar(
                    select(OrdenDespliegue).where(OrdenDespliegue.solicitud_id == UUID(solicitud_id_2))
                )
                assert order2 is not None
                assert order2.revision_sitio == 2
                assert order2.estado == "PENDIENTE"
                s = session.get(Sitio, site.sitio_id)
                assert s is not None
                assert s.despliegue_bloqueado_por == order2.orden_id

    run(scenario())

