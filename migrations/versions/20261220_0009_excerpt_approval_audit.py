"""Keep an immutable audit trail for approved excerpt versions."""

import sqlalchemy as sa
from alembic import op

revision = "20261220_0009"
down_revision = "20261220_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "article_excerpt_approval_events",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("approved_excerpt", sa.Text(), nullable=False),
        sa.Column("excerpt_source_url", sa.String(length=2048), nullable=False),
        sa.Column("excerpt_start_offset", sa.Integer(), nullable=False),
        sa.Column("excerpt_end_offset", sa.Integer(), nullable=False),
        sa.Column("excerpt_source_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_article_excerpt_approval_events_article_id_articles"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["reviewers.id"],
            name=op.f("fk_article_excerpt_approval_events_reviewer_id_reviewers"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_article_excerpt_approval_events")),
        sa.CheckConstraint(
            "length(trim(approved_excerpt)) > 0",
            name=op.f("ck_article_excerpt_approval_events_excerpt_event_text_nonempty"),
        ),
        sa.CheckConstraint(
            "excerpt_start_offset >= 0 AND excerpt_end_offset > excerpt_start_offset",
            name=op.f("ck_article_excerpt_approval_events_excerpt_event_offsets_valid"),
        ),
        sa.CheckConstraint(
            "length(excerpt_source_hash) = 64",
            name=op.f("ck_article_excerpt_approval_events_excerpt_event_source_hash_length"),
        ),
    )
    op.create_index(
        "ix_article_excerpt_approval_events_article_id",
        "article_excerpt_approval_events",
        ["article_id"],
        unique=False,
    )
    op.execute(
        """
        CREATE FUNCTION reject_excerpt_approval_event_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            RAISE EXCEPTION 'article excerpt approval events are append-only';
        END;
        $fn$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_excerpt_approval_events_append_only
        BEFORE UPDATE OR DELETE ON article_excerpt_approval_events
        FOR EACH ROW EXECUTE FUNCTION reject_excerpt_approval_event_mutation()
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER trg_excerpt_approval_events_append_only ON article_excerpt_approval_events"
    )
    op.execute("DROP FUNCTION reject_excerpt_approval_event_mutation()")
    op.drop_index(
        "ix_article_excerpt_approval_events_article_id",
        table_name="article_excerpt_approval_events",
    )
    op.drop_table("article_excerpt_approval_events")
