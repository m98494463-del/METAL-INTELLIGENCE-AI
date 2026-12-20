"""Add distributed external AI budget controls and redacted usage accounting."""

import sqlalchemy as sa
from alembic import op

revision = "20261220_0008"
down_revision = "20261220_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ai_provider_controls",
        sa.Column("provider_name", sa.String(length=50), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("provider_name", name=op.f("pk_ai_provider_controls")),
    )
    op.execute(
        sa.text(
            "INSERT INTO ai_provider_controls (provider_name, updated_at) "
            "VALUES ('openai-compatible', CURRENT_TIMESTAMP)"
        )
    )

    op.create_table(
        "ai_usage_events",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.Column("reserved_cost_microusd", sa.BigInteger(), nullable=False),
        sa.Column("actual_cost_microusd", sa.BigInteger(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_ai_usage_events_article_id_articles"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_usage_events")),
        sa.CheckConstraint(
            "status IN ('reserved', 'completed', 'uncertain')",
            name=op.f("ck_ai_usage_events_ai_usage_status_valid"),
        ),
        sa.CheckConstraint(
            "request_count >= 1 AND request_count <= 2",
            name=op.f("ck_ai_usage_events_ai_usage_request_count"),
        ),
        sa.CheckConstraint(
            "reserved_cost_microusd >= 0",
            name=op.f("ck_ai_usage_events_ai_usage_reserved_cost"),
        ),
        sa.CheckConstraint(
            "actual_cost_microusd IS NULL OR actual_cost_microusd >= 0",
            name=op.f("ck_ai_usage_events_ai_usage_actual_cost"),
        ),
    )
    op.create_index(
        "ix_ai_usage_events_run_created",
        "ai_usage_events",
        ["run_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_ai_usage_events_status_lease",
        "ai_usage_events",
        ["status", "lease_expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_ai_usage_events_created",
        "ai_usage_events",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ai_usage_events_created", table_name="ai_usage_events")
    op.drop_index("ix_ai_usage_events_status_lease", table_name="ai_usage_events")
    op.drop_index("ix_ai_usage_events_run_created", table_name="ai_usage_events")
    op.drop_table("ai_usage_events")
    op.drop_table("ai_provider_controls")
