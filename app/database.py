import logging
from pathlib import Path

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import declarative_base
from app.config import BASE_DIR, settings


def _database_url() -> str:
    url = str(settings.database_url)
    prefix = "sqlite+aiosqlite:///"
    if url.startswith(prefix):
        path = url[len(prefix):]
        if path and path != ":memory:" and not Path(path).is_absolute():
            url = prefix + (BASE_DIR / path).as_posix()
    return url


engine = create_async_engine(
    _database_url(),
    future=True,
    echo=False,
)


if str(settings.database_url).startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        """WAL + busy_timeout keep concurrent background writes from locking the DB.

        foreign_keys is off by default in SQLite, so ON DELETE CASCADE in the models
        would otherwise never fire at the database level.
        """
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

Base = declarative_base()


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session


async def init_db() -> None:
    """Create missing tables and bring existing ones up to date."""
    # Imported here so the tables are registered on Base.metadata even when the
    # caller only imports this module (app.models imports Base back).
    from app import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.run_sync(_migrate_users_to_google)

    async with engine.begin() as conn:
        await conn.run_sync(_add_missing_columns)
        await conn.run_sync(_ensure_indexes)


def _migrate_users_to_google(conn) -> None:
    inspector = inspect(conn)
    if "users" not in inspector.get_table_names():
        return
    columns = {column["name"]: column for column in inspector.get_columns("users")}
    groq_column = columns.get("groq_key")
    if "google_sub" in columns and groq_column is not None and groq_column["nullable"]:
        return

    logging.info("Rebuilding users for Google sign-in")

    def value(name: str) -> str:
        return name if name in columns else "NULL"

    key_valid = "COALESCE(key_valid, 1)" if "key_valid" in columns else "1"

    conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
    try:
        conn.exec_driver_sql(
            "CREATE TABLE users_new ("
            " id INTEGER NOT NULL PRIMARY KEY,"
            " google_sub VARCHAR(64),"
            " email VARCHAR(255),"
            " name VARCHAR(255),"
            " picture VARCHAR(500),"
            " groq_key VARCHAR(128),"
            " label VARCHAR(255),"
            " key_valid BOOLEAN,"
            " created_at DATETIME,"
            " last_seen_at DATETIME,"
            " last_verified_at DATETIME)"
        )
        conn.exec_driver_sql(
            "INSERT INTO users_new "
            "(id, google_sub, email, name, picture, groq_key, label, key_valid, "
            " created_at, last_seen_at, last_verified_at) "
            f"SELECT id, {value('google_sub')}, {value('email')}, {value('name')}, "
            f"{value('picture')}, {value('groq_key')}, {value('label')}, {key_valid}, "
            f"{value('created_at')}, {value('last_seen_at')}, {value('last_verified_at')} "
            "FROM users"
        )
        conn.exec_driver_sql("DROP TABLE users")
        conn.exec_driver_sql("ALTER TABLE users_new RENAME TO users")
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)"
        )
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_users_email ON users (email)")
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_groq_key ON users (groq_key)"
        )
    finally:
        try:
            broken = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        except Exception:
            logging.warning("Could not run the foreign key check after the users rebuild")
            broken = []
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    if broken:
        logging.warning("users rebuild left %d dangling foreign key(s)", len(broken))


def _add_missing_columns(conn) -> None:
    """`create_all` never touches an existing table, so new columns need an ALTER TABLE.

    Only additive, SQLite-compatible changes are handled here: no drops, no type changes.
    """
    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(conn.dialect)}"
            if column.default is not None and getattr(column.default, "is_scalar", False):
                ddl += f" DEFAULT {_sql_literal(column.default.arg)}"
            conn.execute(text(ddl))


def _ensure_indexes(conn) -> None:
    """`create_all` does not add indexes to tables that already exist."""
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_recordings_user_created "
            "ON recordings (user_id, created_at)"
        )
    )
    conn.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)")
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_email ON users (email)"))
    conn.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_groq_key ON users (groq_key)")
    )


def _sql_literal(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"
