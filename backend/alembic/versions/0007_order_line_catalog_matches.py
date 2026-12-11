"""snapshot catalog matches on order lines

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11

Adds a nullable JSON ``catalog_matches`` to ``order_lines``: the catalog
articles with negotiated prices that matched the line when the request was
submitted. Stored as a snapshot so approvers see exactly what the requester
was warned about, even if catalog prices change later. NULL = not checked
(e.g. rows created before this migration); [] = checked, no match.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("order_lines", sa.Column("catalog_matches", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("order_lines", "catalog_matches")
