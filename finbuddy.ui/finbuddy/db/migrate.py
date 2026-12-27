"""Back up and migrate FinBuddy SQLite databases to the current schema."""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .schema_checks import (
    CURRENT_SCHEMA_VERSION,
    create_fresh_schema,
    current_schema_issues,
    require_supported_sqlite,
)


MAX_AMOUNT_PAISE = 99_999_999_999
MAX_RAW_TEXT_LENGTH = 10_000
MAX_MERCHANT_LENGTH = 256
CATEGORIES = {
    "Food",
    "Travel",
    "Shopping",
    "Bills/Recharge",
    "Fees",
    "Entertainment",
    "Others",
}
TXN_TYPES = {"debit", "credit"}
STANDARD_TRANSACTION_INDEXES = {
    "idx_transactions_date": ("date",),
    "idx_transactions_category": ("category",),
    "idx_transactions_type": ("txn_type",),
    "idx_transactions_import_batch": ("import_batch_id",),
}


def _backup_database(database_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = backup_dir / f"{database_path.stem}_before_migration_{timestamp}.sqlite3"
    with closing(sqlite3.connect(database_path)) as source, closing(
        sqlite3.connect(backup_path)
    ) as target:
        source.backup(target)
    backup_uri = f"{backup_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(backup_uri, uri=True)) as backup:
        integrity_results = backup.execute("PRAGMA integrity_check").fetchall()
        if integrity_results != [("ok",)]:
            raise RuntimeError(
                f"backup integrity check failed for {backup_path}: {integrity_results!r}"
            )
        foreign_key_errors = backup.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise RuntimeError(
                f"backup has foreign-key violations for {backup_path}: "
                f"{foreign_key_errors!r}"
            )
    return backup_path


def _capture_transaction_objects(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, str]]:
    """Capture explicit transaction indexes/triggers before a table rebuild."""
    objects: list[tuple[str, str, str]] = []
    for row in connection.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE tbl_name = 'transactions' AND type IN ('index', 'trigger') "
        "AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ):
        object_type, name, sql = row
        if sql is None:
            continue
        if object_type == "index":
            columns = tuple(
                item[2]
                for item in connection.execute(f"PRAGMA index_info({name})")
            )
            index_list = {
                item[1]: (bool(item[2]), item[3], bool(item[4]))
                for item in connection.execute("PRAGMA index_list(transactions)")
            }
            is_unique, origin, is_partial = index_list.get(name, (False, "", False))
            if name in STANDARD_TRANSACTION_INDEXES:
                if (
                    columns != STANDARD_TRANSACTION_INDEXES[name]
                    or is_unique
                    or origin != "c"
                    or is_partial
                ):
                    raise ValueError(
                        f"index {name} conflicts with a required FinBuddy index; "
                        "migration stopped before rebuilding transactions"
                    )
                continue
        objects.append((object_type, name, sql))

    unique_constraints = [
        row[1]
        for row in connection.execute("PRAGMA index_list(transactions)")
        if row[3] == "u"
    ]
    if unique_constraints:
        names = ", ".join(unique_constraints)
        raise ValueError(
            "transactions has table-level unique constraints that cannot be "
            f"recreated as standalone objects ({names}); migration stopped before rebuild"
        )
    return objects


def _restore_transaction_objects(
    connection: sqlite3.Connection,
    objects: list[tuple[str, str, str]],
) -> None:
    for object_type, name, sql in objects:
        try:
            connection.execute(sql)
        except sqlite3.DatabaseError as error:
            raise ValueError(
                f"could not preserve custom {object_type} {name!r}; "
                "migration rolled back"
            ) from error


def _amount_to_paise(value: object, row_id: int) -> int:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"row {row_id}: amount is not numeric") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"row {row_id}: amount must be finite and non-negative")
    paise = amount * 100
    if paise != paise.to_integral_value():
        raise ValueError(f"row {row_id}: amount has more than two decimal places")
    amount_paise = int(paise)
    if amount_paise > MAX_AMOUNT_PAISE:
        raise ValueError(f"row {row_id}: amount exceeds ₹999,999,999.99")
    return amount_paise


def _preflight(
    connection: sqlite3.Connection,
    amount_column: str = "amount",
) -> list[tuple[object, ...]]:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(transactions)")
    }
    required = {
        "id",
        "raw_text",
        amount_column,
        "date",
        "txn_type",
        "merchant",
        "category",
        "created_at",
    }
    missing = required - columns
    if missing:
        raise ValueError("legacy schema is missing columns: " + ", ".join(sorted(missing)))

    migrated_rows = []
    for row in connection.execute(
        f"""SELECT id, raw_text, {amount_column}, date, txn_type, merchant, category, created_at
           FROM transactions ORDER BY id"""
    ):
        row_id, raw_text, amount_value, date_text, txn_type, merchant, category, created_at = row
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError(f"row {row_id}: raw_text is missing or blank")
        if len(raw_text) > MAX_RAW_TEXT_LENGTH:
            raise ValueError(f"row {row_id}: raw_text exceeds 10000 characters")
        if amount_column == "amount_paise":
            if not isinstance(amount_value, int):
                raise ValueError(f"row {row_id}: stored amount_paise is not an integer")
            amount_paise = amount_value
            if amount_paise < 0 or amount_paise > MAX_AMOUNT_PAISE:
                raise ValueError(f"row {row_id}: amount_paise is outside the allowed range")
        else:
            amount_paise = _amount_to_paise(amount_value, row_id)
        try:
            parsed_date = date.fromisoformat(date_text)
        except (TypeError, ValueError) as error:
            raise ValueError(f"row {row_id}: date is invalid") from error
        if len(date_text) != 10 or parsed_date.isoformat() != date_text:
            raise ValueError(f"row {row_id}: date is not exact YYYY-MM-DD")
        if txn_type not in TXN_TYPES:
            raise ValueError(f"row {row_id}: invalid txn_type {txn_type!r}")
        if category not in CATEGORIES:
            raise ValueError(f"row {row_id}: invalid category {category!r}")
        if merchant is not None:
            if not str(merchant).strip():
                merchant = None
            elif len(str(merchant)) > MAX_MERCHANT_LENGTH:
                raise ValueError(f"row {row_id}: merchant exceeds 256 characters")
        migrated_rows.append(
            (row_id, raw_text, amount_paise, date_text, txn_type, merchant, category, created_at)
        )
    return migrated_rows


def migrate_database(database_path: Path, backup_dir: Path | None = None) -> Path | None:
    require_supported_sqlite()
    if not database_path.exists():
        raise FileNotFoundError(f"database does not exist: {database_path}")

    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError(
                f"SQLite foreign-key enforcement could not be enabled for {database_path}"
            )
        objects = connection.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('table', 'view', 'index', 'trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        tables = {
            name
            for object_type, name in objects
            if object_type == "table"
        }
        if "transactions" not in tables:
            if objects:
                raise ValueError(
                    "database has schema objects but no transactions table; refusing to "
                    "treat a partial database as fresh"
                )
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            create_fresh_schema(connection, schema)
            return None

        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(transactions)")
        }
        current_version = 0
        if "schema_migrations" in tables:
            migration_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(schema_migrations)")
            }
            if not {"version", "applied_at"}.issubset(migration_columns):
                raise ValueError("schema_migrations table has an incomplete definition")
            version_rows = connection.execute(
                "SELECT version, typeof(version) FROM schema_migrations"
            ).fetchall()
            if any(
                storage_type != "integer"
                or not isinstance(version, int)
                or version < 1
                for version, storage_type in version_rows
            ):
                raise ValueError("schema_migrations contains invalid version values")
            current_version = max((row[0] for row in version_rows), default=0)
        if current_version > CURRENT_SCHEMA_VERSION:
            raise ValueError(
                f"database schema version {current_version} is newer than this migration tool"
            )
        if "amount_paise" in columns and current_version >= CURRENT_SCHEMA_VERSION:
            issues = current_schema_issues(connection, require_current_version=True)
            if issues:
                raise ValueError(
                    "database claims schema version 3 but is incomplete: "
                    + "; ".join(issues)
                )
            return None

        if "amount_paise" in columns and current_version >= 2:
            backup_path = _backup_database(
                database_path,
                backup_dir or database_path.parent / "backups",
            )
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS import_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_name TEXT NOT NULL CHECK (
                        length(trim(source_name)) BETWEEN 1 AND 256
                    ),
                    imported_at TEXT NOT NULL DEFAULT (datetime('now'))
                )"""
            )
            if "import_batch_id" not in columns:
                connection.execute(
                    """ALTER TABLE transactions ADD COLUMN import_batch_id INTEGER
                       REFERENCES import_batches(id)"""
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_transactions_import_batch "
                "ON transactions(import_batch_id)"
            )
            issues = current_schema_issues(connection)
            if issues:
                raise ValueError(
                    "version 2 to 3 migration did not create a complete schema: "
                    + "; ".join(issues)
                )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (3)"
            )
            issues = current_schema_issues(connection, require_current_version=True)
            if issues:
                raise ValueError(
                    "version 2 to 3 migration verification failed: "
                    + "; ".join(issues)
                )
            connection.commit()
            return backup_path

        amount_column = "amount_paise" if "amount_paise" in columns else "amount"
        migrated_rows = _preflight(connection, amount_column)
        backup_path = _backup_database(
            database_path,
            backup_dir or database_path.parent / "backups",
        )

        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        custom_objects = _capture_transaction_objects(connection)
        connection.execute(
            """CREATE TABLE IF NOT EXISTS import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_name TEXT NOT NULL CHECK (
                    length(trim(source_name)) BETWEEN 1 AND 256
                ),
                imported_at TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        connection.execute(
            """CREATE TABLE transactions_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                raw_text TEXT NOT NULL CHECK (length(trim(raw_text)) BETWEEN 1 AND 10000),
                amount_paise INTEGER NOT NULL CHECK (
                    typeof(amount_paise) = 'integer' AND amount_paise BETWEEN 0 AND 99999999999
                ),
                amount REAL GENERATED ALWAYS AS (CAST(amount_paise AS REAL) / 100.0) VIRTUAL,
                date TEXT NOT NULL CHECK (
                    length(date) = 10
                    AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND date(date, '+0 days') = date
                ),
                txn_type TEXT NOT NULL CHECK (txn_type IN ('debit', 'credit')),
                merchant TEXT CHECK (
                    merchant IS NULL OR length(merchant) <= 256 AND length(trim(merchant)) > 0
                ),
                category TEXT NOT NULL DEFAULT 'Others' CHECK (
                    category IN ('Food','Travel','Shopping','Bills/Recharge','Fees','Entertainment','Others')
                ),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                import_batch_id INTEGER REFERENCES import_batches(id)
            )"""
        )
        connection.executemany(
            """INSERT INTO transactions_new
               (id, raw_text, amount_paise, date, txn_type, merchant, category, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            migrated_rows,
        )
        connection.execute("DROP TABLE transactions")
        connection.execute("ALTER TABLE transactions_new RENAME TO transactions")
        connection.execute("CREATE INDEX idx_transactions_date ON transactions(date)")
        connection.execute("CREATE INDEX idx_transactions_category ON transactions(category)")
        connection.execute("CREATE INDEX idx_transactions_type ON transactions(txn_type)")
        connection.execute(
            "CREATE INDEX idx_transactions_import_batch ON transactions(import_batch_id)"
        )
        _restore_transaction_objects(connection, custom_objects)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')) )"
        )
        issues = current_schema_issues(connection)
        if issues:
            raise ValueError(
                "rebuilt database schema verification failed: " + "; ".join(issues)
            )
        connection.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (1)")
        connection.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (2)")
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
            (CURRENT_SCHEMA_VERSION,),
        )
        issues = current_schema_issues(connection, require_current_version=True)
        if issues:
            raise ValueError(
                "migration version recording verification failed: " + "; ".join(issues)
            )
        connection.commit()
        return backup_path
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "databases",
        nargs="*",
        type=Path,
        default=[Path("data/testing.sqlite3"), Path("data/app.sqlite3")],
        help="database paths to migrate (defaults to testing and app databases)",
    )
    parser.add_argument("--backup-dir", type=Path, default=Path("data/backups"))
    args = parser.parse_args()
    for database_path in args.databases:
        backup = migrate_database(database_path, args.backup_dir)
        if backup:
            print(f"Migrated {database_path}; backup saved at {backup}")
        else:
            print(f"{database_path} is already current or was initialized")


if __name__ == "__main__":
    main()
