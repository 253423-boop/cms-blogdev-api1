from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import CreatedUpdatedMixin


class SolicitudConstruccion(CreatedUpdatedMixin, Base):
    __tablename__ = "solicitudes_construccion"
    __table_args__ = (
        ForeignKeyConstraint(
            ["sitio_id", "revision_sitio"],
            ["revisiones_sitio.sitio_id", "revisiones_sitio.revision_sitio"],
            name="fk_solicitudes_construccion_revision",
        ),
        UniqueConstraint("sitio_id", "clave_idempotencia", name="uq_solicitudes_sitio_idempotencia"),
        UniqueConstraint(
            "solicitud_id",
            "sitio_id",
            "revision_sitio",
            name="uq_solicitudes_id_sitio_revision",
        ),
        CheckConstraint(
            "estado IN ('PENDIENTE', 'EN_PROCESO', 'GENERADA', 'FALLIDA')",
            name="ck_solicitudes_construccion_estado",
        ),
        CheckConstraint(
            "huella_peticion ~ '^[0-9a-f]{64}$'",
            name="ck_solicitudes_construccion_huella_sha256",
        ),
        CheckConstraint(
            "checksum_artefacto IS NULL OR checksum_artefacto ~ '^[0-9a-f]{64}$'",
            name="ck_solicitudes_construccion_checksum_sha256",
        ),
        CheckConstraint(
            "estado <> 'GENERADA' OR (artefacto_id IS NOT NULL AND checksum_artefacto IS NOT NULL)",
            name="ck_solicitudes_generada_requiere_artefacto",
        ),
    )

    solicitud_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    sitio_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("sitios.sitio_id"), nullable=False
    )
    revision_sitio: Mapped[int] = mapped_column(nullable=False)
    solicitada_por: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("usuarios.usuario_id"), nullable=False
    )
    clave_idempotencia: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    huella_peticion: Mapped[str] = mapped_column(String(64), nullable=False)
    estado: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDIENTE", server_default=text("'PENDIENTE'")
    )
    artefacto_id: Mapped[str | None] = mapped_column(Text)
    checksum_artefacto: Mapped[str | None] = mapped_column(String(64))
    ultimo_error: Mapped[str | None] = mapped_column(Text)

    sitio: Mapped["Sitio"] = relationship(back_populates="solicitudes_construccion")
    revision: Mapped["RevisionSitio"] = relationship(
        back_populates="solicitudes_construccion", viewonly=True
    )
    solicitada_por_usuario: Mapped["Usuario"] = relationship(
        back_populates="solicitudes_construccion"
    )
    ordenes_despliegue: Mapped[list["OrdenDespliegue"]] = relationship(
        back_populates="solicitud", viewonly=True
    )
