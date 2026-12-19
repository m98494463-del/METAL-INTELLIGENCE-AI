"""افزودن پشتیبانی RSS/Atom: نوع منبع، وضعیت feed و شناسهٔ آیتم‌ها."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_0005"
down_revision = "20261218_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sources",
        sa.Column(
            "kind",
            sa.String(length=20),
            server_default=sa.text("'page'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_sources_source_kind"),
        "sources",
        "kind IN ('page', 'feed')",
    )

    op.create_table(
        "feed_states",
        sa.Column("source_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("etag", sa.String(length=1024), nullable=True),
        sa.Column("last_modified", sa.String(length=1024), nullable=True),
        sa.Column("last_fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.String(length=100), nullable=True),
        sa.Column("last_error", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name=op.f("fk_feed_states_source_id_sources"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("source_id", name=op.f("pk_feed_states")),
    )

    op.create_table(
        "feed_entries",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("feed_source_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("entry_key", sa.String(length=2200), nullable=False),
        sa.Column("guid", sa.String(length=2048), nullable=True),
        sa.Column("link", sa.String(length=2048), nullable=True),
        sa.Column("title", sa.String(length=500), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("materialized_source_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "last_changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["feed_source_id"],
            ["sources.id"],
            name=op.f("fk_feed_entries_feed_source_id_sources"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["materialized_source_id"],
            ["sources.id"],
            name=op.f("fk_feed_entries_materialized_source_id_sources"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feed_entries")),
        # قید یکتایی (feed, entry_key) لنگر idempotency پایش feed است:
        # poll مکرر یا هم‌زمان هرگز رکورد و منبع تکراری نمی‌سازد.
        sa.UniqueConstraint(
            "feed_source_id",
            "entry_key",
            name="uq_feed_entries_source_entry_key",
        ),
        # materialized_source_id عمداً unique نیست: دو feed مختلف می‌توانند
        # به یک منبع صفحه‌ای مشترک برسند.
        sa.CheckConstraint(
            "entry_key LIKE 'guid:%' OR entry_key LIKE 'link:%'",
            name=op.f("ck_feed_entries_feed_entry_key_prefix"),
        ),
    )
    op.create_index(
        "ix_feed_entries_feed_source_id",
        "feed_entries",
        ["feed_source_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_feed_entries_feed_source_id", table_name="feed_entries")
    op.drop_table("feed_entries")
    op.drop_table("feed_states")
    op.drop_constraint(op.f("ck_sources_source_kind"), "sources", type_="check")
    op.drop_column("sources", "kind")
