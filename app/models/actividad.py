from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Actividad(Base):
    """Registro persistente de auditoría e historial para acciones administrativas."""

    __tablename__ = "actividades"
    __table_args__ = (
        Index("ix_actividades_creado_en", text("creado_en DESC")),
        Index("ix_actividades_sitio_creado_en", "sitio_id", text("creado_en DESC")),
        Index("ix_actividades_modulo_creado_en", "modulo", text("creado_en DESC")),
        Index("ix_actividades_tipo_accion", "tipo_accion"),
    )

    actividad_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    sitio_id: Mapped[UUID | None] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("sitios.sitio_id", ondelete="SET NULL"), nullable=True
    )
    usuario_id: Mapped[UUID | None] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("usuarios.usuario_id", ondelete="SET NULL"), nullable=True
    )
    usuario_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    tipo_accion: Mapped[str] = mapped_column(Text, nullable=False)
    modulo: Mapped[str] = mapped_column(Text, nullable=False)
    recurso_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    recurso_nombre: Mapped[str | None] = mapped_column(Text, nullable=True)
    estado_resultado: Mapped[str] = mapped_column(
        Text, nullable=False, default="EXITO", server_default=text("'EXITO'")
    )
    metadatos: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    creado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    sitio: Mapped["Sitio | None"] = relationship(foreign_keys=[sitio_id])
    usuario: Mapped["Usuario | None"] = relationship(foreign_keys=[usuario_id])
