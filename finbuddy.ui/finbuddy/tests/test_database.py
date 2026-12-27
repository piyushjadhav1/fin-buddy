"""Tests for the FinBuddy SQLite data-access layer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
import sqlite3
import shutil
from contextlib import contextmanager
from unittest.mock import patch

from db import Database, Transaction
from db.load_csv import load_csv
from db.migrate import migrate_database
from db.validate import validate_database


@contextmanager
def sqlite_connection(path: Path):
    connection = sqlite3.connect(path)
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


class DuplicateCandidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_dir.name) / "test.sqlite3")

    def tearDown(self) -> None:
        self.database.close()
        self.temp_dir.cleanup()

    @staticmethod
    def transaction(
        *,
        raw_text: str = "UPI debit",
        amount: int = 75,
        merchant: str | None = "Campus Cafe",
    ) -> Transaction:
        return Transaction(
            raw_text=raw_text,
            amount=amount,
            date="2026-10-14",
            txn_type="debit",
            merchant=merchant,
            category="Food",
        )

    def test_flags_all_matching_rows_without_dropping_or_merging(self) -> None:
        first_id = self.database.add_transaction(self.transaction())
        second_id = self.database.add_transaction(
            self.transaction(raw_text="UPI debit ref 123", merchant=" campus cafe ")
        )

        candidates = self.database.list_duplicate_candidates()

        self.assertEqual({row["id"] for row in candidates}, {first_id, second_id})
        self.assertTrue(all(row["is_duplicate_candidate"] for row in candidates))
        self.assertTrue(all(row["duplicate_group_size"] == 2 for row in candidates))
        totals = self.database.spending_by_category()
        self.assertEqual(totals[0]["transaction_count"], 2)
        self.assertEqual(totals[0]["total_amount"], 150)

    def test_missing_merchant_uses_normalized_raw_text(self) -> None:
        self.database.add_transaction(
            self.transaction(raw_text="UPI debit reference 1", merchant=None)
        )
        self.database.add_transaction(
            self.transaction(raw_text=" upi debit reference 1 ", merchant=None)
        )
        self.database.add_transaction(
            self.transaction(raw_text="UPI debit reference 2", merchant=None)
        )

        candidates = self.database.list_duplicate_candidates()

        self.assertEqual(len(candidates), 2)
        self.assertTrue(all(row["duplicate_group_size"] == 2 for row in candidates))

    def test_candidate_flag_is_recomputed_after_permanent_deletion(self) -> None:
        first_id = self.database.add_transaction(self.transaction())
        self.database.add_transaction(self.transaction(raw_text="UPI debit ref 2"))
        self.assertEqual(len(self.database.list_duplicate_candidates()), 2)

        self.assertTrue(self.database.delete_transaction(first_id))
        self.assertEqual(self.database.list_duplicate_candidates(), [])

    def test_bulk_import_source_is_recorded_without_storing_full_path(self) -> None:
        inserted = self.database.add_transactions(
            [self.transaction(), self.transaction(raw_text="UPI debit ref 2")],
            import_source="student_dataset.csv",
        )

        batches = self.database.list_import_batches()

        self.assertEqual(inserted, 2)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["source_name"], "student_dataset.csv")
        self.assertEqual(batches[0]["transaction_count"], 2)

    def test_failed_bulk_import_rolls_back_rows_and_import_batch(self) -> None:
        self.database._connection.executescript(
            """
            CREATE TRIGGER reject_selected_transaction
            BEFORE INSERT ON transactions
            WHEN NEW.raw_text = 'reject this row'
            BEGIN
                SELECT RAISE(ABORT, 'forced test failure');
            END;
            """
        )
        self.database._connection.commit()

        with self.assertRaises(sqlite3.IntegrityError):
            self.database.add_transactions(
                [
                    self.transaction(raw_text="first row"),
                    self.transaction(raw_text="reject this row"),
                ],
                import_source="rollback-sample.csv",
            )

        self.assertEqual(self.database.list_transactions(), [])
        self.assertEqual(self.database.list_import_batches(), [])

    def test_validator_accepts_fresh_database(self) -> None:
        self.assertEqual(validate_database(self.database.path), [])

    def test_current_database_migration_is_idempotent_on_a_copy(self) -> None:
        copied_path = Path(self.temp_dir.name) / "current-copy.sqlite3"
        backup_dir = Path(self.temp_dir.name) / "should-not-be-created"
        shutil.copy2(self.database.path, copied_path)
        with sqlite_connection(copied_path) as connection:
            before = connection.execute(
                "SELECT COUNT(*) FROM transactions"
            ).fetchone()[0]
            versions_before = connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()

        self.assertIsNone(migrate_database(copied_path, backup_dir))
        self.assertFalse(backup_dir.exists())
        with sqlite_connection(copied_path) as connection:
            after = connection.execute(
                "SELECT COUNT(*) FROM transactions"
            ).fetchone()[0]
            versions_after = connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        self.assertEqual(after, before)
        self.assertEqual(versions_after, versions_before)

    def test_database_rejects_unsupported_sqlite_runtime(self) -> None:
        path = Path(self.temp_dir.name) / "unsupported-runtime.sqlite3"
        with patch("db.schema_checks.sqlite3.sqlite_version_info", (3, 30, 0)):
            with self.assertRaisesRegex(RuntimeError, "requires SQLite 3.31.0"):
                Database(path)
        self.assertFalse(path.exists())

    def test_validator_reports_incomplete_schema_without_crashing(self) -> None:
        malformed_path = Path(self.temp_dir.name) / "incomplete.sqlite3"
        with sqlite_connection(malformed_path) as connection:
            connection.executescript(
                """
                CREATE TABLE transactions (
                    raw_text TEXT,
                    amount_paise INTEGER,
                    amount REAL,
                    date TEXT,
                    txn_type TEXT,
                    merchant TEXT,
                    category TEXT,
                    created_at TEXT,
                    import_batch_id INTEGER
                );
                CREATE TABLE import_batches (
                    id INTEGER PRIMARY KEY,
                    source_name TEXT NOT NULL,
                    imported_at TEXT NOT NULL
                );
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO schema_migrations(version) VALUES (3);
                """
            )

        errors = validate_database(malformed_path)

        self.assertTrue(any("transactions.id is missing" in error for error in errors))

    def test_table_rebuild_preserves_custom_index_and_trigger(self) -> None:
        legacy_path = Path(self.temp_dir.name) / "legacy_with_custom_objects.sqlite3"
        with sqlite_connection(legacy_path) as connection:
            connection.executescript(
                """
                CREATE TABLE transaction_audit (
                    id INTEGER PRIMARY KEY,
                    transaction_id INTEGER NOT NULL
                );
                CREATE TABLE transactions (
                    id INTEGER PRIMARY KEY,
                    raw_text TEXT NOT NULL,
                    amount REAL NOT NULL,
                    date TEXT NOT NULL,
                    txn_type TEXT NOT NULL,
                    merchant TEXT,
                    category TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO schema_migrations(version) VALUES (1);
                INSERT INTO transactions
                    (id, raw_text, amount, date, txn_type, merchant, category, created_at)
                VALUES
                    (7, 'UPI debit', 75.00, '2026-10-14', 'debit',
                     'Campus Cafe', 'Food', '2026-10-14 10:00:00');
                CREATE INDEX idx_custom_merchant ON transactions(merchant);
                CREATE TRIGGER audit_new_transaction
                AFTER INSERT ON transactions
                BEGIN
                    INSERT INTO transaction_audit(transaction_id) VALUES (NEW.id);
                END;
                """
            )

        backup_path = migrate_database(
            legacy_path,
            Path(self.temp_dir.name) / "verified-backups",
        )

        self.assertIsNotNone(backup_path)
        with sqlite_connection(backup_path) as backup:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        with Database(legacy_path) as migrated:
            indexes = {
                row["name"]
                for row in migrated._connection.execute(
                    "PRAGMA index_list(transactions)"
                )
            }
            trigger = migrated._connection.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'trigger' AND name = 'audit_new_transaction'"
            ).fetchone()
            self.assertIn("idx_custom_merchant", indexes)
            self.assertIsNotNone(trigger)
            migrated.add_transaction(self.transaction(raw_text="new audited row"))
            audit_count = migrated._connection.execute(
                "SELECT COUNT(*) FROM transaction_audit"
            ).fetchone()[0]
            self.assertEqual(audit_count, 1)

    def test_csv_loader_records_the_input_filename_as_provenance(self) -> None:
        input_path = Path(self.temp_dir.name) / "cleaned_sample.csv"
        output_path = Path(self.temp_dir.name) / "loaded.sqlite3"
        input_path.write_text(
            "raw_text,amount,date,txn_type,merchant,category\n"
            'UPI debit,75.00,2026-10-14,debit,Campus Cafe,Food\n',
            encoding="utf-8",
        )

        self.assertEqual(load_csv(input_path, output_path), 1)
        with Database(output_path) as loaded_database:
            batches = loaded_database.list_import_batches()
            self.assertEqual(batches[0]["source_name"], "cleaned_sample.csv")
            self.assertEqual(batches[0]["transaction_count"], 1)

    def test_version_two_database_migrates_without_inventing_provenance(self) -> None:
        legacy_path = Path(self.temp_dir.name) / "legacy.sqlite3"
        with sqlite_connection(legacy_path) as connection:
            connection.executescript(
                """
                CREATE TABLE transactions (
                    id INTEGER PRIMARY KEY,
                    raw_text TEXT NOT NULL CHECK (
                        length(trim(raw_text)) BETWEEN 1 AND 10000
                    ),
                    amount_paise INTEGER NOT NULL CHECK (
                        typeof(amount_paise) = 'integer'
                        AND amount_paise BETWEEN 0 AND 99999999999
                    ),
                    amount REAL GENERATED ALWAYS AS (amount_paise / 100.0) VIRTUAL,
                    date TEXT NOT NULL CHECK (
                        length(date) = 10
                        AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                        AND date(date, '+0 days') = date
                    ),
                    txn_type TEXT NOT NULL CHECK (txn_type IN ('debit', 'credit')),
                    merchant TEXT CHECK (
                        merchant IS NULL OR
                        length(merchant) <= 256 AND length(trim(merchant)) > 0
                    ),
                    category TEXT NOT NULL CHECK (
                        category IN (
                            'Food', 'Travel', 'Shopping', 'Bills/Recharge',
                            'Fees', 'Entertainment', 'Others'
                        )
                    ),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO schema_migrations(version) VALUES (2);
                INSERT INTO transactions
                    (id, raw_text, amount_paise, date, txn_type, merchant, category, created_at)
                VALUES (41, 'UPI debit', 7500, '2026-10-14', 'debit',
                        'Campus Cafe', 'Food', '2026-10-14 10:00:00');
                CREATE INDEX idx_transactions_date ON transactions(date);
                CREATE INDEX idx_transactions_category ON transactions(category);
                CREATE INDEX idx_transactions_type ON transactions(txn_type);
                """
            )

        backup_path = migrate_database(
            legacy_path, Path(self.temp_dir.name) / "backups"
        )

        self.assertIsNotNone(backup_path)
        self.assertTrue(backup_path.exists())
        with Database(legacy_path) as migrated:
            row = migrated.list_transactions()[0]
            self.assertEqual(row["id"], 41)
            self.assertIsNone(row["import_batch_id"])
            self.assertEqual(migrated.list_import_batches(), [])


if __name__ == "__main__":
    unittest.main()
