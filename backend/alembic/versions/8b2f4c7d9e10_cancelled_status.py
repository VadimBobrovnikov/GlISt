"""add cancelled status to query and analysis_run

Revision ID: 8b2f4c7d9e10
Revises: 1f7c2b9d4e10
Create Date: 2026-12-12

Терминальный статус «отменён» нужен для серверной отмены ожидающих и
выполняющихся анализов.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "8b2f4c7d9e10"
down_revision: str | None = "1f7c2b9d4e10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_STATUSES = (
    "'ожидает', 'в обработке', 'завершён', 'не прошёл проверку', "
    "'данные недоступны', 'ошибка', 'отменён'"
)
_OLD_STATUSES = (
    "'ожидает', 'в обработке', 'завершён', 'не прошёл проверку', "
    "'данные недоступны', 'ошибка'"
)


def _replace_status_constraint(table: str, name: str, statuses: str) -> None:
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, f"status IN ({statuses})")


def upgrade() -> None:
    _replace_status_constraint("query", "query_status_check", _NEW_STATUSES)
    _replace_status_constraint(
        "analysis_run", "analysis_run_status_check", _NEW_STATUSES
    )


def downgrade() -> None:
    _replace_status_constraint("query", "query_status_check", _OLD_STATUSES)
    _replace_status_constraint(
        "analysis_run", "analysis_run_status_check", _OLD_STATUSES
    )
