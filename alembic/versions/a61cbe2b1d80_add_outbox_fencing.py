"""add outbox fencing

Revision ID: a61cbe2b1d80
Revises: 023e5795e779
Create Date: 2026-10-23
"""

from alembic import op
import sqlalchemy as sa


revision = "a61cbe2b1d80"
down_revision = "023e5795e779"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "entregas_pendientes",
        sa.Column("fence_version", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.create_check_constraint(
        "ck_entregas_pendientes_fence_no_negativo",
        "entregas_pendientes",
        "fence_version >= 0",
    )
    op.create_index(
        "ix_entregas_pendientes_elegibles",
        "entregas_pendientes",
        ["proximo_envio_en", "entrega_id"],
        postgresql_where=sa.text("estado_entrega = 'PENDIENTE'"),
    )


def downgrade() -> None:
    op.drop_index("ix_entregas_pendientes_elegibles", table_name="entregas_pendientes")
    op.drop_constraint(
        "ck_entregas_pendientes_fence_no_negativo",
        "entregas_pendientes",
        type_="check",
    )
    op.drop_column("entregas_pendientes", "fence_version")
