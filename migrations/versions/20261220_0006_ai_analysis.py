import sqlalchemy as sa
from alembic import op

revision = "20261220_0006"
down_revision = "20261219_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "article_analyses",
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("relation_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'completed'"),
            nullable=False,
        ),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("translated_title", sa.String(length=500), nullable=True),
        sa.Column("translated_text", sa.Text(), nullable=True),
        sa.Column(
            "extracted_data",
            sa.JSON(),
            server_default=sa.text("'{}'"),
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
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_article_analyses_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("article_id", name=op.f("pk_article_analyses")),
        sa.CheckConstraint(
            "status IN ('completed', 'failed')",
            name=op.f("ck_article_analyses_ai_analysis_status_valid"),
        ),
    )
    op.create_index(
        "ix_article_analyses_provider_model",
        "article_analyses",
        ["provider", "model"],
        unique=False,
    )

    op.create_table(
        "article_relations",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("related_article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("source_article_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("relation_type", sa.String(length=30), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_article_relations_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["related_article_id"],
            ["articles.id"],
            name=op.f("fk_article_relations_related_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_article_id"],
            ["articles.id"],
            name=op.f("fk_article_relations_source_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_article_relations")),
        sa.UniqueConstraint(
            "article_id",
            "related_article_id",
            "relation_type",
            "source_article_id",
            name="uq_article_relations_pair_type_source",
        ),
        sa.CheckConstraint(
            "article_id <> related_article_id",
            name=op.f("ck_article_relations_ai_relation_distinct_articles"),
        ),
        sa.CheckConstraint(
            "source_article_id = article_id OR source_article_id = related_article_id",
            name=op.f("ck_article_relations_ai_relation_source_is_endpoint"),
        ),
        sa.CheckConstraint(
            "relation_type IN ('related', 'same_event', 'contradicts')",
            name=op.f("ck_article_relations_ai_relation_type_valid"),
        ),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name=op.f("ck_article_relations_ai_relation_confidence_bounded"),
        ),
    )
    op.create_index(
        "ix_article_relations_article",
        "article_relations",
        ["article_id"],
        unique=False,
    )
    op.create_index(
        "ix_article_relations_related",
        "article_relations",
        ["related_article_id"],
        unique=False,
    )
    op.create_index(
        "ix_article_relations_source",
        "article_relations",
        ["source_article_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_article_relations_source", table_name="article_relations")
    op.drop_index("ix_article_relations_related", table_name="article_relations")
    op.drop_index("ix_article_relations_article", table_name="article_relations")
    op.drop_table("article_relations")
    op.drop_index("ix_article_analyses_provider_model", table_name="article_analyses")
    op.drop_table("article_analyses")
