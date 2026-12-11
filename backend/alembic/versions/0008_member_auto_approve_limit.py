"""per-member auto-approval limit

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11

- ``organization_members.auto_approve_limit`` (nullable): requests created by
  a member with a limit are approved automatically when their total is below
  it; NULL (the default) means the member's requests always need a buyer.
  Set by organization admins per member.
- ``procurement_requests.auto_approved`` (default false): marks an approval
  made by that rule rather than by a person. Explicit, because inferring it
  from ``approved_by IS NULL`` would misclassify manual approvals whose
  approver was deleted (``ON DELETE SET NULL``).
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
    op.create_check_constraint(
        "ck_org_member_auto_approve_limit_positive",
        "organization_members",
        "auto_approve_limit IS NULL OR auto_approve_limit > 0",
    )
    op.add_column(
        "procurement_requests",
        sa.Column(
            "auto_approved", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    op.drop_column("procurement_requests", "auto_approved")
    op.drop_constraint(
        "ck_org_member_auto_approve_limit_positive", "organization_members", type_="check"
    )
    op.drop_column("organization_members", "auto_approve_limit")
