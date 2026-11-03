from types import SimpleNamespace
from uuid import UUID

from app.services.metric_url_resolver import resolve_publication_urls


class FakeSession:
    def __init__(self) -> None:
        self.site = SimpleNamespace(url_publica="https://blogdev.example/")
        self.publications = [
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
        FakeSession(), UUID("00000000-0000-0000-0000-000000000010"), urls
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
