from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, DateTime, Text, func
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Usuario(Base):
    __tablename__ = "usuarios"

    usuario_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False)
    creado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    sesiones: Mapped[list["Sesion"]] = relationship(back_populates="usuario")
    solicitudes_construccion: Mapped[list["SolicitudConstruccion"]] = relationship(
        back_populates="solicitada_por_usuario"
    )
    ordenes_despliegue: Mapped[list["OrdenDespliegue"]] = relationship(
        back_populates="autorizada_por_usuario"
    )
