from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, event, func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.errors import ImmutableRecordError


class RevisionSitio(Base):
    __tablename__ = "revisiones_sitio"
    __table_args__ = (
        CheckConstraint("revision_sitio >= 0", name="ck_revisiones_sitio_no_negativa"),
        CheckConstraint(
            "checksum_snapshot ~ '^[0-9a-f]{64}$'", name="ck_revisiones_sitio_checksum_sha256"
        ),
        CheckConstraint("btrim(motivo) <> ''", name="ck_revisiones_sitio_motivo_no_vacio"),
    )

    sitio_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("sitios.sitio_id"), primary_key=True
    )
    revision_sitio: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_publico: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    checksum_snapshot: Mapped[str] = mapped_column(String(64), nullable=False)
    motivo: Mapped[str] = mapped_column(Text, nullable=False)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    sitio: Mapped["Sitio"] = relationship(back_populates="revisiones")
    solicitudes_construccion: Mapped[list["SolicitudConstruccion"]] = relationship(
        back_populates="revision", viewonly=True
    )
    ordenes_despliegue: Mapped[list["OrdenDespliegue"]] = relationship(
        back_populates="revision", viewonly=True
    )


@event.listens_for(RevisionSitio, "before_update")
def prevent_revision_update(*_: object) -> None:
    """Revisions are immutable snapshots and may only be inserted."""
    raise ImmutableRecordError("Las revisiones de sitio no se pueden modificar.")


@event.listens_for(RevisionSitio, "before_delete")
def prevent_revision_delete(*_: object) -> None:
    """Historical revisions must not be removed through the ORM."""
    raise ImmutableRecordError("Las revisiones de sitio no se pueden eliminar.")
