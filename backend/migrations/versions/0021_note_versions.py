"""Add the note_versions archive for supersede-not-delete."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0021_note_versions"
down_revision = "0020_api_token_agent_principal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # create_all runs before migrations and may already have installed this table.
    if op.get_context().as_sql or not inspect(op.get_bind()).has_table(
        "note_versions"
    ):
        op.create_table(
            "note_versions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("path", sa.String(length=512), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=512), nullable=False),
            sa.Column("note_type", sa.String(length=128), nullable=True),
            sa.Column("status", sa.String(length=128), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("frontmatter_json", sa.Text(), nullable=False),
            sa.Column("created", sa.String(length=256), nullable=True),
            sa.Column("updated", sa.String(length=256), nullable=True),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.String(length=128), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=True),
            sa.Column("scan_timestamp", sa.String(length=128), nullable=True),
            sa.Column("valid_from", sa.String(length=128), nullable=True),
            sa.Column("valid_until", sa.String(length=128), nullable=True),
            sa.Column("transaction_from", sa.String(length=128), nullable=True),
            sa.Column("transaction_until", sa.String(length=128), nullable=True),
            sa.Column("superseded_reason", sa.String(length=32), nullable=True),
            sa.Column("archived_at", sa.String(length=128), nullable=False),
        )
        op.create_index(
            "ix_note_versions_path_version",
            "note_versions",
            ["path", "version"],
            unique=True,
        )
        op.create_index(
            "ix_note_versions_transaction_until",
            "note_versions",
            ["transaction_until"],
        )


def downgrade() -> None:
    if op.get_context().as_sql or inspect(op.get_bind()).has_table("note_versions"):
        op.drop_index("ix_note_versions_path_version", table_name="note_versions")
        op.drop_index(
            "ix_note_versions_transaction_until", table_name="note_versions"
        )
        op.drop_table("note_versions")