"""آزمون ساخت Engine بدون برقراری اتصال ضمنی."""

from pydantic import SecretStr

from metal_intelligence.config import Settings
from metal_intelligence.db.session import create_database_engine, create_session_factory


def test_engine_uses_postgresql_and_pre_ping():
    settings = Settings(
        _env_file=None,
        database_url=SecretStr(
            "postgresql+psycopg://user:password@localhost:5432/metal_intelligence"
        ),
    )
    engine = create_database_engine(settings)

    try:
        assert engine.dialect.name == "postgresql"
        assert engine.pool._pre_ping is True
        factory = create_session_factory(engine)
        assert factory.kw["autoflush"] is False
        assert factory.kw["expire_on_commit"] is False
    finally:
        engine.dispose()
