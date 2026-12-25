import os
import time
from typing import Generator
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from app.core.config import settings
from app.core.logging import logger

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

    @event.listens_for(query_engine, "before_cursor_execute")
    def _sqlite_set_timeout(conn, _cursor, _statement, _parameters, _context, _executemany):
        deadline = time.monotonic() + (settings.QUERY_TIMEOUT_MS / 1000.0)
        raw = conn.connection.dbapi_connection
        raw.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)

    @event.listens_for(query_engine, "after_cursor_execute")
    def _sqlite_clear_timeout(conn, _cursor, _statement, _parameters, _context, _executemany):
        conn.connection.dbapi_connection.set_progress_handler(None, 0)

    @event.listens_for(query_engine, "handle_error")
    def _sqlite_clear_timeout_on_error(exception_context):
        if exception_context.connection is not None:
            raw = exception_context.connection.connection.dbapi_connection
            if raw is not None:
                raw.set_progress_handler(None, 0)
elif not settings.READONLY_DATABASE_URL:
    logger.warning(
        "READONLY_DATABASE_URL is not set; query_engine is reusing DATABASE_URL credentials."
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
