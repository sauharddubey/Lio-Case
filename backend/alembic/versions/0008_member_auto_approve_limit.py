"""per-member auto-approval limit

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11

Adds a nullable ``auto_approve_limit`` to ``organization_members``. Requests
created by a member with a limit are approved automatically when their total
is below it; NULL (the default) means the member's requests always need a
buyer. Set by organization admins per member.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "organization_members",
        sa.Column("auto_approve_limit", sa.Numeric(12, 2), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("organization_members", "auto_approve_limit")
