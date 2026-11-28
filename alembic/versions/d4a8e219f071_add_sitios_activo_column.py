"""add activo column to sitios

Revision ID: d4a8e219f071
Revises: c7f3e1a8b942
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa


revision = "d4a8e219f071"
down_revision = "c7f3e1a8b942"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Agregar columna activo con default TRUE para no alterar los datos existentes
    op.add_column(
        "sitios",
        sa.Column(
            "activo",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    # 2. Índice compuesto para acelerar el ordenamiento y filtrado de sitios activos
    op.create_index(
        "ix_sitios_activo_slug",
        "sitios",
        ["activo", "slug"],
    )


def downgrade() -> None:
    op.drop_index("ix_sitios_activo_slug", table_name="sitios")
    op.drop_column("sitios", "activo")
