import os
from typing import Generator
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from app.core.config import settings

db_url = settings.DATABASE_URL
is_sqlite = db_url.startswith("sqlite")

# SQLite needs a writable parent directory for the database file.
if is_sqlite:
    sqlite_path = db_url.split("sqlite:///", 1)[1] if "sqlite:///" in db_url else ""
    if sqlite_path and sqlite_path != ":memory:" and "mode=memory" not in sqlite_path:
        os.makedirs(os.path.dirname(os.path.abspath(sqlite_path)), exist_ok=True)

engine_options = {
    "pool_pre_ping": True,
    "pool_size": 5 if is_sqlite else 10,
    "max_overflow": 5 if is_sqlite else 20,
}
if is_sqlite:
    # FastAPI runs sync endpoints in a thread pool, so connections cross threads.
    engine_options["connect_args"] = {"check_same_thread": False}

engine = create_engine(db_url, **engine_options)

if is_sqlite:
    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

# Dedicated engine for executing user queries with strict read-only enforcement
readonly_url = settings.READONLY_DATABASE_URL or settings.DATABASE_URL
readonly_is_sqlite = readonly_url.startswith("sqlite")

query_engine_options = {
    "pool_pre_ping": True,
}
if readonly_is_sqlite:
    query_engine_options["pool_size"] = 5
    query_engine_options["max_overflow"] = 5
    query_engine_options["connect_args"] = {"check_same_thread": False}
else:
    query_engine_options["connect_args"] = {
        "options": f"-c statement_timeout={settings.QUERY_TIMEOUT_MS} -c default_transaction_read_only=on"
    } if "postgresql" in readonly_url else {}

query_engine = create_engine(readonly_url, **query_engine_options)

if readonly_is_sqlite:
    @event.listens_for(query_engine, "connect")
    def _configure_sqlite_readonly(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA query_only=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
