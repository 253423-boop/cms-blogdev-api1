from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import CreatedUpdatedMixin


class Publicacion(CreatedUpdatedMixin, Base):
    __tablename__ = "publicaciones"
    __table_args__ = (
        UniqueConstraint("sitio_id", "slug", name="uq_publicaciones_sitio_slug"),
        ForeignKeyConstraint(
            ["sitio_id", "categoria_id"],
            ["categorias.sitio_id", "categorias.categoria_id"],
            name="fk_publicaciones_categoria_mismo_sitio",
        ),
        CheckConstraint(
            "estado IN ('BORRADOR', 'PUBLICADA', 'ARCHIVADA')",
            name="ck_publicaciones_estado",
        ),
        CheckConstraint("revision_publicacion >= 1", name="ck_publicaciones_revision_positiva"),
    )

    publicacion_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    sitio_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("sitios.sitio_id"), nullable=False
    )
    titulo: Mapped[str | None] = mapped_column(String(150))
    slug: Mapped[str | None] = mapped_column(Text)
    contenido: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[str] = mapped_column(
        String(16), nullable=False, default="BORRADOR", server_default=text("'BORRADOR'")
    )
    categoria_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    plantilla_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("plantillas.plantilla_id"), nullable=False
    )
    revision_publicacion: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    imagen_portada: Mapped[str | None] = mapped_column(Text, nullable=True)

    sitio: Mapped["Sitio"] = relationship(back_populates="publicaciones")
    categoria: Mapped["Categoria | None"] = relationship(
        back_populates="publicaciones", overlaps="sitio,publicaciones"
    )
    plantilla: Mapped["Plantilla"] = relationship(back_populates="publicaciones")
