"""Add reviewer-approved excerpt provenance for excerpt-only rights."""

import sqlalchemy as sa
from alembic import op

revision = "20261220_0007"
down_revision = "20261220_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("articles", sa.Column("approved_excerpt", sa.Text(), nullable=True))
    op.add_column(
        "articles", sa.Column("excerpt_source_url", sa.String(length=2048), nullable=True)
    )
    op.add_column("articles", sa.Column("excerpt_start_offset", sa.Integer(), nullable=True))
    op.add_column("articles", sa.Column("excerpt_end_offset", sa.Integer(), nullable=True))
    op.add_column(
        "articles", sa.Column("excerpt_reviewed_by", sa.Uuid(as_uuid=True), nullable=True)
    )
    op.add_column(
        "articles", sa.Column("excerpt_reviewed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("articles", sa.Column("excerpt_source_hash", sa.String(length=64), nullable=True))
    op.create_foreign_key(
        op.f("fk_articles_excerpt_reviewed_by_reviewers"),
        "articles",
        "reviewers",
        ["excerpt_reviewed_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_articles_article_excerpt_attribution"),
        "articles",
        "(approved_excerpt IS NULL AND excerpt_source_url IS NULL "
        "AND excerpt_start_offset IS NULL AND excerpt_end_offset IS NULL "
        "AND excerpt_reviewed_by IS NULL AND excerpt_reviewed_at IS NULL "
        "AND excerpt_source_hash IS NULL) OR "
        "(approved_excerpt IS NOT NULL AND length(trim(approved_excerpt)) > 0 "
        "AND excerpt_source_url IS NOT NULL AND excerpt_start_offset IS NOT NULL "
        "AND excerpt_end_offset IS NOT NULL AND excerpt_start_offset >= 0 "
        "AND excerpt_end_offset > excerpt_start_offset "
        "AND excerpt_reviewed_by IS NOT NULL AND excerpt_reviewed_at IS NOT NULL "
        "AND excerpt_source_hash IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_articles_article_excerpt_attribution"), "articles", type_="check")
    op.drop_constraint(
        op.f("fk_articles_excerpt_reviewed_by_reviewers"), "articles", type_="foreignkey"
    )
    op.drop_column("articles", "excerpt_source_hash")
    op.drop_column("articles", "excerpt_reviewed_at")
    op.drop_column("articles", "excerpt_reviewed_by")
    op.drop_column("articles", "excerpt_end_offset")
    op.drop_column("articles", "excerpt_start_offset")
    op.drop_column("articles", "excerpt_source_url")
    op.drop_column("articles", "approved_excerpt")
