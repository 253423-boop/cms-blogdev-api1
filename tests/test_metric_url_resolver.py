from types import SimpleNamespace
from uuid import UUID
import pytest

from app.services.errors import NotFoundError
from app.services.metric_url_resolver import resolve_publication_urls, _site_base, _slug_for_url


class FakeSession:
    def __init__(self, url_publica: str | None = "https://blogdev.example/", publications=None, site_exists: bool = True) -> None:
        self.site = SimpleNamespace(url_publica=url_publica) if site_exists else None
        self.publications = publications if publications is not None else [
            SimpleNamespace(slug="publicada", publicacion_id=UUID("00000000-0000-0000-0000-000000000001"), estado="PUBLICADA"),
            SimpleNamespace(slug="archivada", publicacion_id=UUID("00000000-0000-0000-0000-000000000002"), estado="ARCHIVADA"),
        ]

    def get(self, _model, _site_id):
        return self.site

    def scalars(self, _query):
        return self.publications


def test_url_resolver_normalizes_only_registered_publication_paths() -> None:
    urls = [
        "https://blogdev.example/publicada",
        "https://blogdev.example/publicada/?utm=source#part",
        "https://blogdev.example/archivada/",
        "https://blogdev.example/",
        "https://blogdev.example/desconocida/",
        "https://other.example/publicada/",
        "https://blogdev.example/publicada/otro/",
    ]

    resolved = resolve_publication_urls(
        FakeSession("https://blogdev.example/"), UUID("00000000-0000-0000-0000-000000000010"), urls
    )

    assert resolved == [
        UUID("00000000-0000-0000-0000-000000000001"),
        UUID("00000000-0000-0000-0000-000000000001"),
        UUID("00000000-0000-0000-0000-000000000002"),
        None,
        None,
        None,
        None,
    ]


def test_url_resolver_supports_prefixed_paths_like_github_pages() -> None:
    session = FakeSession(
        url_publica="https://253423-boop.github.io/blogdev-ivanna/",
        publications=[
            SimpleNamespace(slug="jetpack-compose", publicacion_id=UUID("11111111-1111-1111-1111-111111111111"), estado="PUBLICADA"),
            SimpleNamespace(slug="articulo-archivado", publicacion_id=UUID("22222222-2222-2222-2222-222222222222"), estado="ARCHIVADA"),
        ],
    )
    site_id = UUID("00000000-0000-0000-0000-000000000020")

    urls = [
        "https://253423-boop.github.io/blogdev-ivanna/jetpack-compose",
        "https://253423-boop.github.io/blogdev-ivanna/jetpack-compose/",
        "https://253423-boop.github.io/blogdev-ivanna/jetpack-compose/?utm_medium=social#comentarios",
        "https://253423-boop.github.io/blogdev-ivanna/blog/jetpack-compose.html",
        "https://253423-boop.github.io/blogdev-ivanna/posts/jetpack-compose",
        "https://253423-boop.github.io/blogdev-ivanna/articulos/jetpack-compose.html",
        "https://253423-boop.github.io/blogdev-ivanna/articulo-archivado/",
        "https://253423-boop.github.io/blogdev-ivanna/",
        "https://253423-boop.github.io/blogdev-ivanna/index.html",
        "https://253423-boop.github.io/blogdev-ivanna/inexistente",
        "https://253423-boop.github.io/otro-repo/jetpack-compose",
        "https://other-user.github.io/blogdev-ivanna/jetpack-compose",
        "https://253423-boop.github.io/blogdev-ivanna/jetpack-compose/subseccion/extra",
    ]

    resolved = resolve_publication_urls(session, site_id, urls)

    assert resolved == [
        UUID("11111111-1111-1111-1111-111111111111"), # Direct slug
        UUID("11111111-1111-1111-1111-111111111111"), # Direct slug con trailing slash
        UUID("11111111-1111-1111-1111-111111111111"), # Con query params y hash
        UUID("11111111-1111-1111-1111-111111111111"), # Subcarpeta blog + .html
        UUID("11111111-1111-1111-1111-111111111111"), # Subcarpeta posts
        UUID("11111111-1111-1111-1111-111111111111"), # Subcarpeta articulos + .html
        UUID("22222222-2222-2222-2222-222222222222"), # Publicacion archivada
        None, # Home page del prefijo
        None, # index.html (no es una publicacion registrada)
        None, # Publicacion inexistente
        None, # Otro repositorio en el mismo dominio
        None, # Dominio externo
        None, # Ruta anidada no permitida
    ]


def test_url_resolver_handles_site_without_url_publica() -> None:
    session_none = FakeSession(url_publica=None)
    urls = [
        "https://blogdev.example/publicada",
        "https://253423-boop.github.io/blogdev-ivanna/publicada",
    ]
    resolved_none = resolve_publication_urls(session_none, UUID("00000000-0000-0000-0000-000000000030"), urls)
    assert resolved_none == [None, None]

    session_empty = FakeSession(url_publica="")
    resolved_empty = resolve_publication_urls(session_empty, UUID("00000000-0000-0000-0000-000000000030"), urls)
    assert resolved_empty == [None, None]


def test_url_resolver_raises_for_nonexistent_site() -> None:
    session = FakeSession(site_exists=False)
    with pytest.raises(NotFoundError, match="El sitio no existe"):
        resolve_publication_urls(session, UUID("00000000-0000-0000-0000-000000000040"), ["https://blogdev.example/p"])


def test_url_resolver_rejects_external_and_malformed_urls() -> None:
    session = FakeSession("https://blogdev.example/")
    urls = [
        "http://blogdev.example/publicada", # HTTP en vez de HTTPS
        "ftp://blogdev.example/publicada",
        "javascript:alert(1)",
        "not-a-valid-url",
        "",
        "https://malicious.com/?redirect=https://blogdev.example/publicada",
    ]
    resolved = resolve_publication_urls(session, UUID("00000000-0000-0000-0000-000000000050"), urls)
    assert resolved == [None, None, None, None, None, None]
