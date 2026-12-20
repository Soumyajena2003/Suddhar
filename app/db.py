import logging

from sqlalchemy import create_engine, inspect, text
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


def add_missing_columns() -> list[str]:
    """create_all() never alters an existing table, so a column added in a later release would
    break databases that already exist (e.g. the live Neon one). Add any such column in place."""
    added = []
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have or col.primary_key:
                    continue
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}"
                if col.server_default is not None:
                    ddl += f" NOT NULL DEFAULT '{col.server_default.arg}'"
                conn.execute(text(ddl))
                added.append(f"{table.name}.{col.name}")
    if added:
        logging.getLogger(__name__).warning("Added missing columns: %s", ", ".join(added))
    return added
