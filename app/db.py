from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

from .config import settings

_is_sqlite = settings.database_url.startswith("sqlite")
_args = {"check_same_thread": False} if _is_sqlite else {}
# Serverless: no long-lived pool (use your provider's pooled connection string).
_extra = {"poolclass": NullPool} if (settings.on_vercel and not _is_sqlite) else {"pool_pre_ping": True}
engine = create_engine(settings.database_url, connect_args=_args, **_extra)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
