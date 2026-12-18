"""ایجاد جدول مقالات."""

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
        sa.Column("requested_url", sa.String(length=2048), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("extracted_text", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'new'"),
            nullable=False,
        ),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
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
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name=op.f("fk_articles_source_id_sources"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_articles")),
        sa.UniqueConstraint("url", name=op.f("uq_articles_url")),
        sa.CheckConstraint(
            "status IN ('new', 'extracted', 'published')",
            name=op.f("ck_articles_article_status"),
        ),
    )
    op.create_index(
        "ix_articles_source_id",
        "articles",
        ["source_id"],
        unique=False,
    )
    op.create_index(
        "ix_articles_requested_url",
        "articles",
        ["requested_url"],
        unique=False,
    )
    op.create_index(
        "ix_articles_status",
        "articles",
        ["status"],
        unique=False,
    )
    op.create_table(
        "article_url_aliases",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("requested_url", sa.String(length=2048), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_article_url_aliases_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_article_url_aliases")),
        sa.UniqueConstraint(
            "requested_url",
            name=op.f("uq_article_url_aliases_requested_url"),
        ),
    )


def downgrade() -> None:
    op.drop_table("article_url_aliases")
    op.drop_index("ix_articles_status", table_name="articles")
    op.drop_index("ix_articles_requested_url", table_name="articles")
    op.drop_index("ix_articles_source_id", table_name="articles")
    op.drop_table("articles")
