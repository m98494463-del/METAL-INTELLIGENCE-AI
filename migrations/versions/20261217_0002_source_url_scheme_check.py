"""افزودن قید پایگاه داده برای پذیرش URLهای HTTP و HTTPS."""

from alembic import op

revision = "20261217_0002"
down_revision = "20261217_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "url_http_scheme",
        "sources",
        "url LIKE 'http://%' OR url LIKE 'https://%'",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_sources_url_http_scheme",
        "sources",
        type_="check",
    )
