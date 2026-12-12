"""SQLite's write reservation for snapshot validation and persistence."""

from sqlalchemy.orm import Session


def reserve_sqlite_writer(session: Session) -> None:
    if session.get_bind().dialect.name == "sqlite":
        connection = session.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            # A caller may already have started a deferred transaction.
            connection.exec_driver_sql("UPDATE source_records SET updated_at = updated_at WHERE 0")
