"""ساخت Engine و Session بدون اتصال ضمنی هنگام import."""

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.config import Settings, get_settings


def create_database_engine(settings: Settings | None = None) -> Engine:
    """یک Engine با بررسی اتصال‌های stale ایجاد می‌کند."""
    effective_settings = settings or get_settings()
    return create_engine(
        effective_settings.database_url.get_secret_value(),
        pool_pre_ping=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Session factory با commit/rollback صریح در لایه فراخواننده."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
    )
