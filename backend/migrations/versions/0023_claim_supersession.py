"""Add claims.superseded_at for time-windowed claim supersession digests.

The claims ledger recorded *when a claim was asserted* but not *when it
was superseded* (the successor's ``asserted_at`` is only an indirect
proxy, and deletion supersessions had no timestamp at all).  The
phase 3 "what changed" digest needs a direct transaction-time stamp
on every supersession.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0023_claim_supersession"
down_revision = "0022_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # create_all runs before migrations and may already have installed
    # the column from the updated model.
    if op.get_context().as_sql:
        op.add_column(
            "claims",
            sa.Column("superseded_at", sa.String(length=128), nullable=True),
        )
        return
    columns = {
        column["name"] for column in inspect(op.get_bind()).get_columns("claims")
    }
    if "superseded_at" not in columns:
        op.add_column(
            "claims",
            sa.Column("superseded_at", sa.String(length=128), nullable=True),
        )


def downgrade() -> None:
    if op.get_context().as_sql or inspect(op.get_bind()).has_column(
        "claims", "superseded_at"
    ):
        op.drop_column("claims", "superseded_at")