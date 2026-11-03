from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Categoria(Base):
    __tablename__ = "categorias"
    __table_args__ = (
        UniqueConstraint("sitio_id", "nombre_normalizado", name="uq_categorias_sitio_nombre_normalizado"),
        UniqueConstraint("sitio_id", "slug", name="uq_categorias_sitio_slug"),
        UniqueConstraint("sitio_id", "categoria_id", name="uq_categorias_sitio_categoria"),
        CheckConstraint("revision_categoria >= 1", name="ck_categorias_revision_positiva"),
    )

    categoria_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    sitio_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), ForeignKey("sitios.sitio_id"), nullable=False
    )
    nombre: Mapped[str] = mapped_column(Text, nullable=False)
    nombre_normalizado: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    descripcion: Mapped[str | None] = mapped_column(Text)
    revision_categoria: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    sitio: Mapped["Sitio"] = relationship(back_populates="categorias")
    publicaciones: Mapped[list["Publicacion"]] = relationship(
        back_populates="categoria", overlaps="sitio,publicaciones"
    )
