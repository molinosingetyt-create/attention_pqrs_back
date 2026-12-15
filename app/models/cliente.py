from sqlalchemy import Boolean, Column, ForeignKey, Integer, String, Table
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


# Vendedores adicionales con los que se comparte el cliente (además del asignado):
# pueden verlo y crear PQRS para él.
cliente_vendedores_compartidos = Table(
    "cliente_vendedores_compartidos",
    Base.metadata,
    Column("cliente_id", ForeignKey("clientes.id", ondelete="CASCADE"), primary_key=True),
    Column("usuario_id", ForeignKey("usuarios.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class Cliente(Base):
    __tablename__ = "clientes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    apellidos: Mapped[str | None] = mapped_column(String(120), nullable=True)
    nit: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    direccion: Mapped[str | None] = mapped_column(String(200), nullable=True)
    telefono: Mapped[str | None] = mapped_column(String(40), nullable=True)
    correo: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    ciudad: Mapped[str | None] = mapped_column(String(100), nullable=True)
    activo: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    vendedor_asignado_id: Mapped[int | None] = mapped_column(
        ForeignKey("usuarios.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sede_id: Mapped[int | None] = mapped_column(
        ForeignKey("sedes.id", ondelete="SET NULL"), nullable=True, index=True
    )

    pqrs = relationship("PQRS", back_populates="cliente")
    vendedor_asignado = relationship(
        "Usuario", foreign_keys=[vendedor_asignado_id], back_populates="clientes_asignados"
    )
    sede = relationship("Sede", back_populates="clientes")
    vendedores_compartidos = relationship(
        "Usuario", secondary=cliente_vendedores_compartidos, lazy="selectin"
    )

    @property
    def vendedores_compartidos_ids(self) -> list[int]:
        return sorted(u.id for u in self.vendedores_compartidos)
