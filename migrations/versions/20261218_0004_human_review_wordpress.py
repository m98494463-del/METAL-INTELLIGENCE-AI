"""افزودن بازبینی انسانی و پیگیری عملیات WordPress Draft."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_0004"
down_revision = "20261217_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reviewers",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("identity_provider", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reviewers")),
        sa.UniqueConstraint("identity_provider", "subject", name=op.f("uq_reviewer_identity")),
    )

    op.add_column(
        "articles",
        sa.Column(
            "review_status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
    )
    op.add_column("articles", sa.Column("reviewed_by", sa.Uuid(as_uuid=True), nullable=True))
    op.add_column("articles", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("articles", sa.Column("review_note", sa.Text(), nullable=True))
    op.add_column("articles", sa.Column("legal_basis", sa.String(length=50), nullable=True))
    op.create_foreign_key(
        op.f("fk_articles_reviewed_by_reviewers"),
        "articles",
        "reviewers",
        ["reviewed_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_articles_article_review_status"),
        "articles",
        "review_status IN ('pending', 'approved', 'rejected')",
    )
    op.create_check_constraint(
        op.f("ck_articles_article_review_attribution"),
        "articles",
        "(review_status = 'pending' AND reviewed_by IS NULL AND reviewed_at IS NULL "
        "AND legal_basis IS NULL) OR "
        "(review_status = 'rejected' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL "
        "AND legal_basis IS NULL) OR "
        "(review_status = 'approved' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL "
        "AND legal_basis IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_articles_article_legal_basis"),
        "articles",
        "legal_basis IS NULL OR legal_basis IN "
        "('licensed', 'permission', 'fair_use', 'public_domain', 'excerpt_only')",
    )
    op.create_index("ix_articles_review_status", "articles", ["review_status"], unique=False)

    op.create_table(
        "article_review_events",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("previous_status", sa.String(length=20), nullable=False),
        sa.Column("decision", sa.String(length=20), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("legal_basis", sa.String(length=50), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_article_review_events_article_id_articles"),
            # سابقهٔ ممیزی حقوقی نباید با حذف مقاله پاک شود؛ حذف مقاله تا
            # تعیین تکلیف رویدادها (بایگانی/حذف نرم) با RESTRICT رد می‌شود.
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["reviewers.id"],
            name=op.f("fk_article_review_events_reviewer_id_reviewers"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_article_review_events")),
        sa.CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name=op.f("ck_article_review_events_review_decision"),
        ),
    )
    op.create_index(
        "ix_article_review_events_article_id",
        "article_review_events",
        ["article_id"],
        unique=False,
    )

    op.create_table(
        "wordpress_publications",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("operation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("wordpress_post_id", sa.BigInteger(), nullable=True),
        sa.Column("wordpress_url", sa.String(length=2048), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'creating'"),
            nullable=False,
        ),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error", sa.String(length=200), nullable=True),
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
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_wordpress_publications_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wordpress_publications")),
        sa.UniqueConstraint("article_id", name=op.f("uq_wordpress_publication_article")),
        sa.UniqueConstraint("operation_id", name=op.f("uq_wordpress_publication_operation")),
        sa.UniqueConstraint("wordpress_post_id", name=op.f("uq_wordpress_publication_post")),
        sa.CheckConstraint(
            "status IN ('creating', 'uncertain', 'conflict', 'failed', 'created')",
            name=op.f("ck_wordpress_publications_wordpress_publication_status"),
        ),
    )
    op.create_index(
        "ix_wordpress_publications_status",
        "wordpress_publications",
        ["status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_wordpress_publications_status", table_name="wordpress_publications")
    op.drop_table("wordpress_publications")
    op.drop_index("ix_article_review_events_article_id", table_name="article_review_events")
    op.drop_table("article_review_events")
    op.drop_index("ix_articles_review_status", table_name="articles")
    op.drop_constraint(op.f("ck_articles_article_legal_basis"), "articles", type_="check")
    op.drop_constraint(op.f("ck_articles_article_review_attribution"), "articles", type_="check")
    op.drop_constraint(op.f("ck_articles_article_review_status"), "articles", type_="check")
    op.drop_constraint(op.f("fk_articles_reviewed_by_reviewers"), "articles", type_="foreignkey")
    op.drop_column("articles", "review_note")
    op.drop_column("articles", "legal_basis")
    op.drop_column("articles", "reviewed_at")
    op.drop_column("articles", "reviewed_by")
    op.drop_column("articles", "review_status")
    op.drop_table("reviewers")
