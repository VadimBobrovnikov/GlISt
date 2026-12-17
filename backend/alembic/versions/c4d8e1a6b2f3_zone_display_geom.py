"""change_zone.display_geom for fast map delivery

Revision ID: c4d8e1a6b2f3
Revises: 8b2f4c7d9e10
Create Date: 2026-12-17

Упрощённая витринная геометрия зон считается один раз при сохранении
результата: `/zones` перестаёт выполнять ST_Union/ST_Area/ST_Simplify на
каждый запрос карты (для Москвы это занимало минуты). Точная статистика
считается по `change_zone.geom` и не меняется.
"""

from __future__ import annotations

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa

from alembic import op

revision: str = "c4d8e1a6b2f3"
down_revision: str | None = "8b2f4c7d9e10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "change_zone",
        sa.Column(
            "display_geom",
            geoalchemy2.types.Geometry(
                geometry_type="MULTIPOLYGON",
                srid=4326,
                dimension=2,
                from_text="ST_GeomFromEWKT",
                name="geometry",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("change_zone", "display_geom")
