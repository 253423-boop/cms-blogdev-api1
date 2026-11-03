from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import CreatedUpdatedMixin


class OrdenDespliegue(CreatedUpdatedMixin, Base):
    __tablename__ = "ordenes_despliegue"
    __table_args__ = (
        ForeignKeyConstraint(
            ["solicitud_id", "sitio_id", "revision_sitio"],
            [
                "solicitudes_construccion.solicitud_id",
                "solicitudes_construccion.sitio_id",
                "solicitudes_construccion.revision_sitio",
            ],
            name="fk_ordenes_solicitud_mismo_sitio_revision",
        ),
        ForeignKeyConstraint(
            ["sitio_id", "revision_sitio"],
            ["revisiones_sitio.sitio_id", "revisiones_sitio.revision_sitio"],
            name="fk_ordenes_despliegue_revision",
        ),
        UniqueConstraint("sitio_id", "clave_idempotencia", name="uq_ordenes_sitio_idempotencia"),
        CheckConstraint(
            "estado IN ('PENDIENTE', 'EN_PROCESO', 'DESPLEGADA', 'FALLIDA')",
            name="ck_ordenes_despliegue_estado",
        ),
        CheckConstraint(
            "huella_peticion ~ '^[0-9a-f]{64}$'",
            name="ck_ordenes_despliegue_huella_sha256",
        ),
        Index(
            "uq_ordenes_despliegue_sitio_activo",
            "sitio_id",
            unique=True,
            postgresql_where=text("estado IN ('PENDIENTE', 'EN_PROCESO')"),
        ),
    )

    orden_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    solicitud_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    sitio_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("sitios.sitio_id"), nullable=False
    )
    revision_sitio: Mapped[int] = mapped_column(nullable=False)
    autorizada_por: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("usuarios.usuario_id"), nullable=False
    )
    clave_idempotencia: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    huella_peticion: Mapped[str] = mapped_column(String(64), nullable=False)
    estado: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDIENTE", server_default=text("'PENDIENTE'")
    )
    despliegue_externo_id: Mapped[str | None] = mapped_column(Text)
    ultimo_error: Mapped[str | None] = mapped_column(Text)

    solicitud: Mapped["SolicitudConstruccion"] = relationship(
        back_populates="ordenes_despliegue", viewonly=True
    )
    sitio: Mapped["Sitio"] = relationship(back_populates="ordenes_despliegue")
    revision: Mapped["RevisionSitio"] = relationship(
        back_populates="ordenes_despliegue", viewonly=True
    )
    autorizada_por_usuario: Mapped["Usuario"] = relationship(back_populates="ordenes_despliegue")
