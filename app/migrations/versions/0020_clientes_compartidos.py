"""Clientes compartidos con varios vendedores.

Revision ID: 0020_clientes_compartidos
Revises: 0019_migrar_analisis_legacy
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020_clientes_compartidos"
down_revision = "0019_migrar_analisis_legacy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cliente_vendedores_compartidos",
        sa.Column(
            "cliente_id",
            sa.Integer(),
            sa.ForeignKey("clientes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "usuario_id",
            sa.Integer(),
            sa.ForeignKey("usuarios.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.create_index(
        "ix_cliente_vendedores_compartidos_usuario_id",
        "cliente_vendedores_compartidos",
        ["usuario_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_cliente_vendedores_compartidos_usuario_id",
        table_name="cliente_vendedores_compartidos",
    )
    op.drop_table("cliente_vendedores_compartidos")
