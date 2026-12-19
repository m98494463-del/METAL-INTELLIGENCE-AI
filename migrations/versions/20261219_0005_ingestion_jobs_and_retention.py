"""افزودن صف پایدار و حفظ روابط مقاله و تاریخچهٔ انتشار."""

import sqlalchemy as sa
from alembic import op

revision = "20261219_0005"
down_revision = "20261218_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # حذف Source نباید به‌صورت آبشاری مقاله یا سابقهٔ Publication را پاک کند.
    op.drop_constraint(op.f("fk_articles_source_id_sources"), "articles", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_articles_source_id_sources"),
        "articles",
        "sources",
        ["source_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # Publication یک دفتر عملیات است؛ حذف مقاله نباید آن را بی‌صدا حذف کند.
    op.drop_constraint(
        op.f("fk_wordpress_publications_article_id_articles"),
        "wordpress_publications",
        type_="foreignkey",
    )
    op.create_foreign_key(
        op.f("fk_wordpress_publications_article_id_articles"),
        "wordpress_publications",
        "articles",
        ["article_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.add_column("articles", sa.Column("content_hash", sa.String(length=64), nullable=True))
    op.create_check_constraint(
        op.f("ck_articles_article_content_hash_length"),
        "articles",
        "content_hash IS NULL OR length(content_hash) = 64",
    )
    op.create_index("ix_articles_content_hash", "articles", ["content_hash"], unique=False)

    op.create_table(
        "ingestion_jobs",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("source_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("3"), nullable=False),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_type", sa.String(length=100), nullable=True),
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
            name=op.f("fk_ingestion_jobs_source_id_sources"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ingestion_jobs")),
        sa.UniqueConstraint(
            "source_id",
            "scheduled_for",
            name="uq_ingestion_jobs_source_schedule",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed')",
            name=op.f("ck_ingestion_jobs_status_valid"),
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name=op.f("ck_ingestion_jobs_attempts_nonnegative"),
        ),
        sa.CheckConstraint(
            "max_attempts BETWEEN 1 AND 20",
            name=op.f("ck_ingestion_jobs_max_attempts_bounded"),
        ),
        sa.CheckConstraint(
            "attempts <= max_attempts",
            name=op.f("ck_ingestion_jobs_attempts_within_limit"),
        ),
        sa.CheckConstraint(
            "(status = 'running' AND lease_expires_at IS NOT NULL) OR "
            "(status <> 'running' AND lease_expires_at IS NULL)",
            name=op.f("ck_ingestion_jobs_lease_matches_status"),
        ),
    )
    op.create_index(
        "ix_ingestion_jobs_status_available",
        "ingestion_jobs",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "ix_ingestion_jobs_status_lease",
        "ingestion_jobs",
        ["status", "lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ingestion_jobs_status_lease", table_name="ingestion_jobs")
    op.drop_index("ix_ingestion_jobs_status_available", table_name="ingestion_jobs")
    op.drop_table("ingestion_jobs")

    op.drop_index("ix_articles_content_hash", table_name="articles")
    op.drop_constraint(op.f("ck_articles_article_content_hash_length"), "articles", type_="check")
    op.drop_column("articles", "content_hash")

    op.drop_constraint(
        op.f("fk_wordpress_publications_article_id_articles"),
        "wordpress_publications",
        type_="foreignkey",
    )
    op.create_foreign_key(
        op.f("fk_wordpress_publications_article_id_articles"),
        "wordpress_publications",
        "articles",
        ["article_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.drop_constraint(op.f("fk_articles_source_id_sources"), "articles", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_articles_source_id_sources"),
        "articles",
        "sources",
        ["source_id"],
        ["id"],
        ondelete="CASCADE",
    )
