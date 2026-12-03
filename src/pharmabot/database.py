import os
from contextlib import contextmanager
from threading import Lock
from typing import Generator
from weakref import WeakSet

from sqlalchemy.engine import Connection, Engine
from sqlmodel import SQLModel, create_engine, Session

# Import models to ensure they are registered with SQLModel.metadata
import pharmabot.models  # noqa: F401

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///pharmabot.db")

engine = create_engine(DATABASE_URL)
_initialized: WeakSet[Engine] = WeakSet()
_schema_lock = Lock()

# Flag to track if the database has been explicitly initialized (for GUI)
_is_connected = False


def is_connected() -> bool:
    """Check if the database has been connected via the GUI."""
    return _is_connected


def init_db(path: str) -> None:
    """Initialize the database connection with the given path."""
    global engine, _is_connected

    target = create_engine(f"sqlite:///{path}")
    _prepare_database(target)
    engine = target
    _is_connected = True


def _migrate_shipping(connection: Connection) -> None:
    columns = {
        row[1]: row for row in connection.exec_driver_sql("PRAGMA table_info(pharmacy)")
    }
    if not columns or "shipping_conflict" in columns:
        return

    connection.exec_driver_sql(
        """
        CREATE TABLE pharmacy_new (
            id INTEGER PRIMARY KEY,
            name VARCHAR NOT NULL UNIQUE,
            base_shipping_cost NUMERIC(5, 2),
            free_shipping_threshold NUMERIC(6, 2),
            free_shipping_strict BOOLEAN,
            shipping_conflict BOOLEAN NOT NULL DEFAULT 0
        )
        """
    )
    connection.exec_driver_sql(
        """
        INSERT INTO pharmacy_new (id, name, base_shipping_cost, free_shipping_threshold)
        SELECT id, name, NULLIF(base_shipping_cost, 0), free_shipping_threshold
        FROM pharmacy
        """
    )
    connection.exec_driver_sql("DROP TABLE pharmacy")
    connection.exec_driver_sql("ALTER TABLE pharmacy_new RENAME TO pharmacy")


def _prepare_database(target: Engine) -> None:
    with _schema_lock:
        if target in _initialized:
            return
        with target.connect() as connection:
            if target.dialect.name == "sqlite":
                foreign_keys = connection.exec_driver_sql(
                    "PRAGMA foreign_keys"
                ).scalar()
                connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
                try:
                    # Serialize schema inspection and replacement across processes.
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                    _migrate_shipping(connection)
                    columns = {
                        row[1]
                        for row in connection.exec_driver_sql(
                            "PRAGMA table_info(pharmacy)"
                        )
                    }
                    if columns:
                        for column in ("website_url", "profile_url"):
                            if column not in columns:
                                connection.exec_driver_sql(
                                    f"ALTER TABLE pharmacy ADD COLUMN {column} VARCHAR"
                                )
                    SQLModel.metadata.create_all(connection)
                    connection.commit()
                finally:
                    connection.rollback()
                    if foreign_keys:
                        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            else:
                with connection.begin():
                    SQLModel.metadata.create_all(connection)
        _initialized.add(target)


def create_db_and_tables() -> None:
    _prepare_database(engine)


@contextmanager
def get_session() -> Generator[Session, None, None]:
    target = engine
    _prepare_database(target)
    with Session(target) as session:
        yield session
