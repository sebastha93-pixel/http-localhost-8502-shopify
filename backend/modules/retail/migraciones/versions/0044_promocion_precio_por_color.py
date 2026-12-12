"""Promoción de PRECIO POR COLOR: el Bazar de Marcas (Sebastián, 2026-12-11).
Cada prenda lleva una etiqueta de color y vale lo de su color: rojo $39.900,
amarillo $59.900, verde $79.900. No hay lista de referencias por color: la
cajera escoge el color de la etiqueta en cada prenda.

  · `precios`: `{"Rojo": 3990000, "Amarillo": 5990000, "Verde": 7990000}` en
    centavos. Una prenda sin color se vende a su precio de siempre.

Aditiva: la columna nueva tiene valor por omisión y las promociones viejas no
cambian.

Revision ID: 0044
Revises: 0043
"""
from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None

_TIPOS_VIEJOS = ("'segunda_a_precio', 'porcentaje', 'regalo_por_monto', "
                 "'porcentaje_por_referencia'")
_VALOR_VIEJO = """
                (tipo = 'segunda_a_precio' AND precio_centavos > 0)
             OR (tipo = 'porcentaje' AND porcentaje > 0 AND porcentaje < 100)
             OR (tipo = 'regalo_por_monto' AND minimo_centavos > 0
                 AND cardinality(referencias) > 0)
             OR (tipo = 'porcentaje_por_referencia'
                 AND jsonb_typeof(porcentajes) = 'object'
                 AND porcentajes <> '{}'::jsonb)"""


def upgrade() -> None:
    op.execute("""
        ALTER TABLE retail.promociones
            DROP CONSTRAINT IF EXISTS promociones_tipo_check,
            DROP CONSTRAINT IF EXISTS promociones_valor_check,
            ADD COLUMN IF NOT EXISTS precios jsonb NOT NULL DEFAULT '{}'
    """)
    op.execute(f"""
        ALTER TABLE retail.promociones
            ADD CONSTRAINT promociones_tipo_check CHECK (
                tipo IN ({_TIPOS_VIEJOS}, 'precio_por_color')),
            ADD CONSTRAINT promociones_valor_check CHECK (
                {_VALOR_VIEJO}
             OR (tipo = 'precio_por_color'
                 AND jsonb_typeof(precios) = 'object'
                 AND precios <> '{{}}'::jsonb))
    """)


def downgrade() -> None:
    op.execute("DELETE FROM retail.promociones WHERE tipo = 'precio_por_color'")
    op.execute("""
        ALTER TABLE retail.promociones
            DROP CONSTRAINT IF EXISTS promociones_valor_check,
            DROP CONSTRAINT IF EXISTS promociones_tipo_check,
            DROP COLUMN IF EXISTS precios
    """)
    op.execute(f"""
        ALTER TABLE retail.promociones
            ADD CONSTRAINT promociones_tipo_check CHECK (tipo IN ({_TIPOS_VIEJOS})),
            ADD CONSTRAINT promociones_valor_check CHECK ({_VALOR_VIEJO})
    """)
