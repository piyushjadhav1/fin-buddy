"""Structural checks and fresh initialization for the current SQLite schema."""

from __future__ import annotations

import re
import sqlite3


CURRENT_SCHEMA_VERSION = 3
MIN_SQLITE_VERSION = (3, 31, 0)

_TRANSACTION_COLUMNS = {
    "id": ("INTEGER", 0, 0),
    "raw_text": ("TEXT", 1, 0),
    "amount_paise": ("INTEGER", 1, 0),
    "amount": ("REAL", 0, 2),
    "date": ("TEXT", 1, 0),
    "txn_type": ("TEXT", 1, 0),
    "merchant": ("TEXT", 0, 0),
    "category": ("TEXT", 1, 0),
    "created_at": ("TEXT", 1, 0),
    "import_batch_id": ("INTEGER", 0, 0),
}
_IMPORT_BATCH_COLUMNS = {
    "id": ("INTEGER", 0, 0),
    "source_name": ("TEXT", 1, 0),
    "imported_at": ("TEXT", 1, 0),
}
_MIGRATION_COLUMNS = {
    "version": ("INTEGER", 0, 0),
    "applied_at": ("TEXT", 1, 0),
}
_INDEX_COLUMNS = {
    "idx_transactions_date": ("date",),
    "idx_transactions_category": ("category",),
    "idx_transactions_type": ("txn_type",),
    "idx_transactions_import_batch": ("import_batch_id",),
}


def require_supported_sqlite() -> None:
    """Fail clearly when generated-column support is unavailable."""
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        required = ".".join(str(part) for part in MIN_SQLITE_VERSION)
        running = sqlite3.sqlite_version
        raise RuntimeError(
            f"FinBuddy requires SQLite {required} or newer; found SQLite {running}."
        )


def _compact(sql: str) -> str:
    return re.sub(r"\s+", "", sql).lower()


def _column_issues(
    connection: sqlite3.Connection,
    table: str,
    expected: dict[str, tuple[str, int, int]],
) -> list[str]:
    actual = {
        row[1]: (str(row[2]).upper(), int(row[3]), int(row[5]), int(row[6]))
        for row in connection.execute(f"PRAGMA table_xinfo({table})")
    }
    issues = []
    for name, (declared_type, not_null, hidden) in expected.items():
        if name not in actual:
            issues.append(f"{table}.{name} is missing")
            continue
        actual_type, actual_not_null, primary_key, actual_hidden = actual[name]
        expected_primary_key = int(name == "id" and table != "schema_migrations")
        if name == "version":
            expected_primary_key = 1
        if (
            actual_type != declared_type
            or actual_not_null != not_null
            or actual_hidden != hidden
            or primary_key != expected_primary_key
        ):
            issues.append(f"{table}.{name} has an unexpected column definition")
    return issues


def current_schema_issues(
    connection: sqlite3.Connection,
    *,
    require_current_version: bool = False,
) -> list[str]:
    """Describe structural gaps in schema version 3 without modifying the DB."""
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    issues: list[str] = []
    for table in ("transactions", "import_batches", "schema_migrations"):
        if table not in tables:
            issues.append(f"missing table {table}")
    if issues:
        return issues

    issues.extend(_column_issues(connection, "transactions", _TRANSACTION_COLUMNS))
    issues.extend(_column_issues(connection, "import_batches", _IMPORT_BATCH_COLUMNS))
    issues.extend(_column_issues(connection, "schema_migrations", _MIGRATION_COLUMNS))

    transaction_sql_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'transactions'"
    ).fetchone()
    transaction_sql = _compact(transaction_sql_row[0] or "")
    required_fragments = {
        "raw_text length check": "check(length(trim(raw_text))between1and10000)",
        "integer paise range check": "typeof(amount_paise)='integer'andamount_paisebetween0and99999999999",
        "generated rupee amount": "amountrealgeneratedalwaysas(",
        "date length check": "length(date)=10",
        "date shape check": "dateglob'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
        "canonical date check": "date(date,'+0days')=date",
        "transaction type check": "txn_typein('debit','credit')",
        "merchant length check": "length(merchant)<=256andlength(trim(merchant))>0",
        "category check": "categoryin(",
    }
    for label, fragment in required_fragments.items():
        if fragment not in transaction_sql:
            issues.append(f"transactions is missing the expected {label}")
    amount_expressions = (
        "cast(amount_paiseasreal)/100.0)virtual",
        "amount_paise/100.0)virtual",
    )
    if not any(expression in transaction_sql for expression in amount_expressions):
        issues.append("transactions has an unexpected generated rupee amount expression")
    for category in (
        "Food",
        "Travel",
        "Shopping",
        "Bills/Recharge",
        "Fees",
        "Entertainment",
        "Others",
    ):
        if f"'{category.lower()}'" not in transaction_sql:
            issues.append(f"transactions is missing category {category}")

    import_batches_sql_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'import_batches'"
    ).fetchone()
    import_batches_sql = _compact(import_batches_sql_row[0] or "")
    if "length(trim(source_name))between1and256" not in import_batches_sql:
        issues.append("import_batches is missing the source_name length check")

    foreign_keys = connection.execute(
        "PRAGMA foreign_key_list(transactions)"
    ).fetchall()
    if not any(
        row[2] == "import_batches" and row[3] == "import_batch_id" and row[4] == "id"
        for row in foreign_keys
    ):
        issues.append("transactions.import_batch_id does not reference import_batches.id")

    indexes = {
        row[1]: (bool(row[2]), row[3], bool(row[4]))
        for row in connection.execute("PRAGMA index_list(transactions)")
    }
    for name, expected_columns in _INDEX_COLUMNS.items():
        if name not in indexes:
            issues.append(f"missing index {name}")
            continue
        unique, origin, partial = indexes[name]
        columns = tuple(
            row[2]
            for row in connection.execute(f"PRAGMA index_info({name})")
        )
        if (
            columns != expected_columns
            or unique
            or origin != "c"
            or partial
        ):
            issues.append(f"index {name} has an unexpected definition")

    if require_current_version:
        migration_columns = {
            row[1] for row in connection.execute("PRAGMA table_xinfo(schema_migrations)")
        }
        version_rows = (
            [
                (row[0], row[1])
                for row in connection.execute(
                    "SELECT version, typeof(version) "
                    "FROM schema_migrations ORDER BY version"
                )
            ]
            if "version" in migration_columns
            else []
        )
        invalid_versions = [
            value
            for value, storage_type in version_rows
            if storage_type != "integer" or not isinstance(value, int) or value < 1
        ]
        versions = [
            value
            for value, storage_type in version_rows
            if storage_type == "integer" and isinstance(value, int)
        ]
        if invalid_versions:
            issues.append("schema_migrations contains invalid version values")
        if not versions or max(versions) != CURRENT_SCHEMA_VERSION:
            latest = max(versions) if versions else "none"
            issues.append(f"schema_migrations records version {latest}, expected 3")

    return issues


def create_fresh_schema(
    connection: sqlite3.Connection,
    schema_sql: str,
) -> None:
    """Create and verify a fresh current schema in one transaction."""
    connection.execute("PRAGMA foreign_keys = ON")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("SQLite foreign-key enforcement could not be enabled")
    try:
        connection.executescript("BEGIN IMMEDIATE;\n" + schema_sql)
        issues = current_schema_issues(connection)
        if issues:
            raise RuntimeError("fresh schema verification failed: " + "; ".join(issues))
        connection.executemany(
            "INSERT INTO schema_migrations(version) VALUES (?)",
            ((1,), (2,), (CURRENT_SCHEMA_VERSION,)),
        )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
