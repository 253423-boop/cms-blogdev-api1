from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.mixins import CreatedUpdatedMixin


class EntregaPendiente(CreatedUpdatedMixin, Base):
    __tablename__ = "entregas_pendientes"
    __table_args__ = (
        UniqueConstraint("tipo", "referencia_id", name="uq_entregas_tipo_referencia"),
        CheckConstraint("tipo IN ('CONSTRUIR', 'DESPLEGAR')", name="ck_entregas_pendientes_tipo"),
        CheckConstraint(
            "estado_entrega IN ('PENDIENTE', 'ENTREGADA')",
            name="ck_entregas_pendientes_estado",
        ),
        CheckConstraint("intentos_envio >= 0", name="ck_entregas_pendientes_intentos_no_negativos"),
        CheckConstraint("fence_version >= 0", name="ck_entregas_pendientes_fence_no_negativo"),
        CheckConstraint(
            "(reclamada_hasta IS NULL) = (reclamante_id IS NULL)",
            name="ck_entregas_pendientes_lease_coherente",
        ),
        Index(
            "ix_entregas_pendientes_elegibles",
            "proximo_envio_en",
            "entrega_id",
            postgresql_where=text("estado_entrega = 'PENDIENTE'"),
        ),
    )

    entrega_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    tipo: Mapped[str] = mapped_column(String(16), nullable=False)
    referencia_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    estado_entrega: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDIENTE", server_default=text("'PENDIENTE'")
    )
    intentos_envio: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    fence_version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    proximo_envio_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    reclamada_hasta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reclamante_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    ultimo_error: Mapped[str | None] = mapped_column(Text)
