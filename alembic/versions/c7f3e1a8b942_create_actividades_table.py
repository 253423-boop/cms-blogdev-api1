"""create actividades table

Revision ID: c7f3e1a8b942
Revises: a61cbe2b1d80
Create Date: 2026-11-16
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "c7f3e1a8b942"
down_revision = "a61cbe2b1d80"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "actividades",
        sa.Column("actividad_id", sa.UUID(), primary_key=True, nullable=False),
        sa.Column("sitio_id", sa.UUID(), sa.ForeignKey("sitios.sitio_id", ondelete="SET NULL"), nullable=True),
        sa.Column("usuario_id", sa.UUID(), sa.ForeignKey("usuarios.usuario_id", ondelete="SET NULL"), nullable=True),
        sa.Column("usuario_email", sa.Text(), nullable=True),
        sa.Column("tipo_accion", sa.Text(), nullable=False),
        sa.Column("modulo", sa.Text(), nullable=False),
        sa.Column("recurso_id", sa.Text(), nullable=True),
        sa.Column("recurso_nombre", sa.Text(), nullable=True),
        sa.Column("estado_resultado", sa.Text(), nullable=False, server_default=sa.text("'EXITO'")),
        sa.Column("metadatos", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("creado_en", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_actividades_creado_en",
        "actividades",
        [sa.text("creado_en DESC")],
    )
    op.create_index(
        "ix_actividades_sitio_creado_en",
        "actividades",
        ["sitio_id", sa.text("creado_en DESC")],
    )
    op.create_index(
        "ix_actividades_modulo_creado_en",
        "actividades",
        ["modulo", sa.text("creado_en DESC")],
    )
    op.create_index(
        "ix_actividades_tipo_accion",
        "actividades",
        ["tipo_accion"],
    )


def downgrade() -> None:
    op.drop_index("ix_actividades_tipo_accion", table_name="actividades")
    op.drop_index("ix_actividades_modulo_creado_en", table_name="actividades")
    op.drop_index("ix_actividades_sitio_creado_en", table_name="actividades")
    op.drop_index("ix_actividades_creado_en", table_name="actividades")
    op.drop_table("actividades")
