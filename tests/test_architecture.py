from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_application_uses_the_controller_layer() -> None:
    main_source = (ROOT / "app" / "main.py").read_text(encoding="utf-8")

    assert "from app.controllers.auth import router as auth_router" in main_source
    assert "from app.controllers.preview import create_preview_app" in main_source
    assert "@router.post" in (ROOT / "app" / "controllers" / "auth.py").read_text(encoding="utf-8")
    assert "from app.controllers.auth import *" in (
        ROOT / "app" / "api" / "routes" / "auth.py"
    ).read_text(encoding="utf-8")


def test_services_delegate_persistence_to_repositories() -> None:
    for service_name in ("construcciones.py", "despliegues.py"):
        source = (ROOT / "app" / "services" / service_name).read_text(encoding="utf-8")
        assert "app.repository" in source

    for service_name in ("categorias.py", "outbox.py", "publicaciones.py"):
        source = (ROOT / "app" / "services" / service_name).read_text(encoding="utf-8")
        assert "app.repository" in source
        assert not re.search(
            r"session\.(?:add|add_all|delete|execute|flush|get|query|scalar|scalars)\(",
            source,
        )

    assert (ROOT / "app" / "repository").is_dir()


def test_workers_and_integrations_hold_their_implementations() -> None:
    worker_source = (ROOT / "app" / "workers" / "outbox.py").read_text(encoding="utf-8")
    assert "def run_worker" in worker_source
    assert "from app.workers.outbox import *" in (ROOT / "app" / "worker.py").read_text(encoding="utf-8")
    assert "class API2DispatchClient" in (
        ROOT / "app" / "integrations" / "api2_dispatch.py"
    ).read_text(encoding="utf-8")
