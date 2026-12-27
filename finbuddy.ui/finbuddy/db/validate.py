"""Validate a FinBuddy SQLite database without changing it."""

from __future__ import annotations

import argparse
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from .schema_checks import MIN_SQLITE_VERSION, current_schema_issues


ALLOWED_TYPES = {"debit", "credit"}
ALLOWED_CATEGORIES = {
    "Food",
    "Travel",
    "Shopping",
    "Bills/Recharge",
    "Fees",
    "Entertainment",
    "Others",
}


def validate_database(path: str | Path) -> list[str]:
    """Return validation errors for *path*; return an empty list when valid."""
    database_path = Path(path)
    if not database_path.exists():
        return [f"database does not exist: {database_path}"]
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        required = ".".join(str(part) for part in MIN_SQLITE_VERSION)
        return [
            f"SQLite {required} or newer is required; found {sqlite3.sqlite_version}"
        ]

    errors: list[str] = []
    database_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(database_uri, uri=True)
    except sqlite3.DatabaseError as error:
        return [f"cannot open database read-only: {error}"]

    with closing(connection):
        connection.row_factory = sqlite3.Row

        try:
            integrity_results = connection.execute("PRAGMA integrity_check").fetchall()
            if not integrity_results:
                errors.append("SQLite integrity_check returned no result")
            elif not (
                len(integrity_results) == 1 and integrity_results[0][0] == "ok"
            ):
                errors.extend(
                    f"SQLite integrity_check: {result[0]}"
                    for result in integrity_results
                )
        except sqlite3.DatabaseError as error:
            errors.append(f"SQLite integrity_check failed: {error}")

        try:
            structural_errors = current_schema_issues(
                connection,
                require_current_version=True,
            )
            errors.extend(f"schema: {issue}" for issue in structural_errors)
        except sqlite3.DatabaseError as error:
            structural_errors = [str(error)]
            errors.append(f"schema inspection failed: {error}")

        try:
            foreign_key_errors = connection.execute(
                "PRAGMA foreign_key_check"
            ).fetchall()
            for foreign_key_error in foreign_key_errors:
                errors.append(
                    "foreign key violation in table "
                    f"{foreign_key_error[0]} at row {foreign_key_error[1]}"
                )
        except sqlite3.DatabaseError as error:
            errors.append(f"foreign-key check failed: {error}")

        if not structural_errors:
            try:
                rows = connection.execute(
                    """
                    SELECT id, raw_text, amount_paise, date, txn_type, merchant,
                           category, created_at
                    FROM transactions
                    """
                ).fetchall()
                for row in rows:
                    prefix = f"transaction id {row['id']}"
                    raw_text = row["raw_text"]
                    if not isinstance(raw_text, str) or not raw_text.strip():
                        errors.append(f"{prefix}: raw_text is missing or not text")
                    elif len(raw_text) > 10_000:
                        errors.append(f"{prefix}: raw_text exceeds 10000 characters")

                    amount_paise = row["amount_paise"]
                    if amount_paise is None:
                        errors.append(f"{prefix}: amount is missing")
                    elif not isinstance(amount_paise, int):
                        errors.append(f"{prefix}: amount_paise is not an integer")
                    elif amount_paise < 0:
                        errors.append(f"{prefix}: amount is negative")
                    elif amount_paise > 99_999_999_999:
                        errors.append(f"{prefix}: amount exceeds ₹999,999,999.99")

                    date_value = row["date"]
                    if not isinstance(date_value, str):
                        errors.append(f"{prefix}: date is missing or not text")
                    else:
                        try:
                            parsed_date = date.fromisoformat(date_value)
                        except ValueError:
                            errors.append(f"{prefix}: date is not ISO YYYY-MM-DD")
                        else:
                            if (
                                len(date_value) != 10
                                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_value)
                                or parsed_date.isoformat() != date_value
                            ):
                                errors.append(f"{prefix}: date is not exact YYYY-MM-DD")

                    if row["txn_type"] not in ALLOWED_TYPES:
                        errors.append(
                            f"{prefix}: unsupported txn_type {row['txn_type']!r}"
                        )
                    if row["category"] not in ALLOWED_CATEGORIES:
                        errors.append(
                            f"{prefix}: unsupported category {row['category']!r}"
                        )
                    merchant = row["merchant"]
                    if merchant is not None:
                        if not isinstance(merchant, str) or not merchant.strip():
                            errors.append(f"{prefix}: blank merchant should be NULL")
                        elif len(merchant) > 256:
                            errors.append(f"{prefix}: merchant exceeds 256 characters")
                    created_at = row["created_at"]
                    try:
                        datetime.fromisoformat(created_at)
                    except (TypeError, ValueError):
                        errors.append(f"{prefix}: created_at is not a valid timestamp")

                batches = connection.execute(
                    "SELECT id, source_name, imported_at FROM import_batches"
                ).fetchall()
                for batch in batches:
                    prefix = f"import batch id {batch['id']}"
                    source_name = batch["source_name"]
                    if (
                        not isinstance(source_name, str)
                        or not source_name.strip()
                    ):
                        errors.append(f"{prefix}: source_name is missing or blank")
                    elif len(source_name) > 256:
                        errors.append(f"{prefix}: source_name exceeds 256 characters")
                    try:
                        datetime.fromisoformat(batch["imported_at"])
                    except (TypeError, ValueError):
                        errors.append(f"{prefix}: imported_at is not a valid timestamp")
            except sqlite3.DatabaseError as error:
                errors.append(f"could not validate transaction/import rows: {error}")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "database",
        nargs="?",
        type=Path,
        default=Path("data/testing.sqlite3"),
        help="SQLite database to validate",
    )
    args = parser.parse_args()
    errors = validate_database(args.database)
    if errors:
        print(f"FAIL: {len(errors)} database issue(s) found")
        for error in errors:
            print(f"- {error}")
        raise SystemExit(1)
    print(f"PASS: {args.database} has no database validation issues")


if __name__ == "__main__":
    main()
