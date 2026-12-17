"""ایجاد جدول مقاله‌ها با وضعیت پردازش و حقوق نشر."""

import sqlalchemy as sa
from alembic import op

revision = "20261217_0003"
down_revision = "20261217_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "articles",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("source_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("original_url", sa.String(length=2048), nullable=False),
        sa.Column("title", sa.String(length=1000), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "processing_status",
            sa.String(length=24),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "copyright_status",
            sa.String(length=24),
            server_default=sa.text("'unknown'"),
            nullable=False,
        ),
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
        sa.CheckConstraint(
            "processing_status IN ('pending', 'processing', 'extracted', 'failed')",
            name="ck_articles_processing_status_valid",
        ),
        sa.CheckConstraint(
            "copyright_status IN ('unknown', 'review_required', 'cleared', 'restricted')",
            name="ck_articles_copyright_status_valid",
        ),
        sa.CheckConstraint(
            "content_hash IS NULL OR length(content_hash) = 64",
            name="ck_articles_content_hash_length",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name="fk_articles_source_id_sources",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_articles"),
        sa.UniqueConstraint(
            "source_id",
            "original_url",
            name="uq_articles_source_original_url",
        ),
    )
    op.create_index(
        "ix_articles_source_published_at",
        "articles",
        ["source_id", "published_at"],
        unique=False,
    )
    op.create_index("ix_articles_content_hash", "articles", ["content_hash"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_articles_content_hash", table_name="articles")
    op.drop_index("ix_articles_source_published_at", table_name="articles")
    op.drop_table("articles")
