"""Explicit, idempotent initialization command for CMS BlogDev."""

from dataclasses import dataclass

from argon2 import PasswordHasher
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.models import Plantilla, Sitio, Usuario
from app.services.errors import ValidationError


STANDARD_TEMPLATE_STRUCTURE = {
    "secciones": ["titulo", "contenido"],
    "tema": {"color_principal": "#A86F7A", "ancho_contenido_px": 760},
}
INITIAL_SITES = (
    {"nombre": "BlogDev", "slug": "blogdev", "editorial_habilitado": True},
    {
        "nombre": "Landing Profesional",
        "slug": "landing-profesional",
        "editorial_habilitado": False,
    },
)


@dataclass(frozen=True)
class SeedResult:
    usuario_creado: bool
    sitios_creados: int
    plantilla_creada: bool


def _normalize_email(email: str) -> str:
    normalized_email = email.strip().casefold()
    if not normalized_email:
        raise ValidationError("INITIAL_ADMIN_EMAIL es obligatorio.")
    return normalized_email


def seed_initial_data(session: Session, *, admin_email: str, admin_password: str) -> SeedResult:
    """Create only missing initial records and never replace existing values."""
    email = _normalize_email(admin_email)
    if not admin_password:
        raise ValidationError("INITIAL_ADMIN_PASSWORD es obligatorio.")

    user = session.scalar(select(Usuario).where(Usuario.email == email))
    user_created = user is None
    if user_created:
        session.add(
            Usuario(
                email=email,
                password_hash=PasswordHasher().hash(admin_password),
                activo=True,
            )
        )

    sites_created = 0
    for initial_site in INITIAL_SITES:
        site = session.scalar(select(Sitio).where(Sitio.slug == initial_site["slug"]))
        if site is None:
            session.add(Sitio(**initial_site))
            sites_created += 1

    template = session.scalar(select(Plantilla).where(Plantilla.nombre == "Estándar"))
    template_created = template is None
    if template_created:
        session.add(Plantilla(nombre="Estándar", estructura=STANDARD_TEMPLATE_STRUCTURE))

    session.flush()
    return SeedResult(
        usuario_creado=user_created,
        sitios_creados=sites_created,
        plantilla_creada=template_created,
    )


def main() -> None:
    settings = get_settings()
    if settings.initial_admin_email is None or settings.initial_admin_password is None:
        raise SystemExit("INITIAL_ADMIN_EMAIL e INITIAL_ADMIN_PASSWORD deben estar configuradas.")

    with get_session_factory().begin() as session:
        result = seed_initial_data(
            session,
            admin_email=settings.initial_admin_email,
            admin_password=settings.initial_admin_password,
        )
    print(
        "Seed completado: "
        f"usuario_creado={result.usuario_creado}, "
        f"sitios_creados={result.sitios_creados}, "
        f"plantilla_creada={result.plantilla_creada}"
    )


if __name__ == "__main__":
    main()
