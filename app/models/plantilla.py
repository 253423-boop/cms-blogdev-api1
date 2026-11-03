from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Integer, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Plantilla(Base):
    __tablename__ = "plantillas"
    __table_args__ = (
        CheckConstraint("nombre = 'Estándar'", name="ck_plantillas_nombre_estandar"),
        CheckConstraint("revision_plantilla >= 1", name="ck_plantillas_revision_positiva"),
    )

    plantilla_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    nombre: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    estructura: Mapped[dict] = mapped_column(JSONB, nullable=False)
    revision_plantilla: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    publicaciones: Mapped[list["Publicacion"]] = relationship(back_populates="plantilla")
