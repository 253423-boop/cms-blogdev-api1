from uuid import UUID, uuid4

from sqlalchemy import Boolean, CheckConstraint, Integer, Text, text
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Sitio(Base):
    __tablename__ = "sitios"
    __table_args__ = (
        CheckConstraint("revision_actual >= 0", name="ck_sitios_revision_actual_no_negativa"),
    )

    sitio_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    nombre: Mapped[str] = mapped_column(Text, nullable=False)
    url_publica: Mapped[str | None] = mapped_column(Text)
    editorial_habilitado: Mapped[bool] = mapped_column(Boolean, nullable=False)
    activo: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    revision_actual: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    despliegue_bloqueado_por: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))

    categorias: Mapped[list["Categoria"]] = relationship(back_populates="sitio")
    publicaciones: Mapped[list["Publicacion"]] = relationship(back_populates="sitio")
    revisiones: Mapped[list["RevisionSitio"]] = relationship(back_populates="sitio")
    solicitudes_construccion: Mapped[list["SolicitudConstruccion"]] = relationship(
        back_populates="sitio"
    )
    ordenes_despliegue: Mapped[list["OrdenDespliegue"]] = relationship(back_populates="sitio")
