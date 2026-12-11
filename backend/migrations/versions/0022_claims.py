"""Add the claims table for the bi-temporal claim layer (phase 2a)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0022_claims"
down_revision = "0021_note_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # create_all runs before migrations and may already have installed this table.
    if op.get_context().as_sql or not inspect(op.get_bind()).has_table("claims"):
        op.create_table(
            "claims",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("note_path", sa.String(length=512), nullable=False),
            sa.Column("subject", sa.String(length=512), nullable=False),
            sa.Column("predicate", sa.String(length=128), nullable=False),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("claim_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("valid_from", sa.String(length=128), nullable=True),
            sa.Column("valid_until", sa.String(length=128), nullable=True),
            sa.Column("asserted_at", sa.String(length=128), nullable=False),
            sa.Column("superseded_by", sa.Integer(), nullable=True),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                server_default="active",
            ),
            sa.Column(
                "source",
                sa.String(length=32),
                nullable=False,
                server_default="frontmatter",
            ),
            sa.Column("confidence", sa.Float(), nullable=False, server_default="1.0"),
        )
        op.create_index("ix_claims_note_path", "claims", ["note_path"])
        op.create_index("ix_claims_predicate", "claims", ["predicate"])
        op.create_index("ix_claims_status", "claims", ["status"])


def downgrade() -> None:
    if op.get_context().as_sql or inspect(op.get_bind()).has_table("claims"):
        op.drop_index("ix_claims_status", table_name="claims")
        op.drop_index("ix_claims_predicate", table_name="claims")
        op.drop_index("ix_claims_note_path", table_name="claims")
        op.drop_table("claims")