from app.core.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from app.main import app


def test_openapi_documents_existing_cookie_bearer_and_browser_requirements() -> None:
    schema = app.openapi()
    schemes = schema["components"]["securitySchemes"]

    assert schemes["AdminSessionCookie"] == {
        "type": "apiKey",
        "description": "Cookie de sesion administrativa emitida por POST /auth/login.",
        "in": "cookie",
        "name": SESSION_COOKIE_NAME,
    }
    assert schemes["API2ServiceBearer"]["scheme"] == "bearer"

    administrative = schema["paths"]["/auth/me"]["get"]
    mutation = schema["paths"]["/publicaciones"]["post"]
    internal = schema["paths"]["/sitios/{sitio_id}/revisiones/{revision}/exportacion"]["get"]
    health = schema["paths"]["/health"]["get"]
    actividad = schema["paths"]["/actividad"]["get"]

    assert administrative["security"] == [{"AdminSessionCookie": []}]
    assert mutation["security"] == [{"AdminSessionCookie": []}]
    assert actividad["security"] == [{"AdminSessionCookie": []}]
    parameters = {item["name"]: item for item in mutation["parameters"]}
    assert parameters[CSRF_HEADER_NAME]["in"] == "header"
    assert parameters["Origin"]["in"] == "header"
    assert internal["security"] == [{"API2ServiceBearer": []}]
    assert "security" not in health
    assert sum(len(item) for item in schema["paths"].values()) == 34
