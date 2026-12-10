"""Opt-in real MySQL tests; all writes are to connection-local temporary tables."""

import contextlib
from datetime import datetime
import io
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from bson import BSON

from etl_generic.transformer_loader import create_query_data, execute_batch_insert, _process_and_insert_batch
from etl_generic.validation_checks import (
    build_validation_snapshot, check_child_cardinality,
    check_checksums, check_null_missing, quote_identifier,
)
from test_validation_checks import column, fixture_schema
from verification_demo import get_connection


@unittest.skipUnless(os.getenv("VALIDATOR_MYSQL_TEST") == "1", "Set VALIDATOR_MYSQL_TEST=1 to test MySQL temporary tables")
class MySQLValidationTests(unittest.TestCase):
    def setUp(self):
        self.connection = get_connection()
        self.addCleanup(self.connection.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.schema = fixture_schema()
        self.schema["tables"].pop("orders_meta")
        self.schema["tables"]["orders"]["columns"].update({
            "occurred": column("DATETIME(6)"), "binary": column("BLOB"),
            "big": column("BIGINT"), "ratio": column("DOUBLE"),
            "numeric_text": column("TEXT"), "boolean_text": column("TEXT"),
        })
        self.schema["tables"]["orders_items"]["columns"]["payload"] = column("JSON")
        suffix = uuid.uuid4().hex
        for config in self.schema["tables"].values():
            config["table_name"] = "validator_test_" + config["table_name"] + "_" + suffix
        self.parent = self.schema["tables"]["orders"]["table_name"]
        self.child = self.schema["tables"]["orders_items"]["table_name"]
        self.docs = [
            {"_id": "r1", "note": None, "enabled": False, "amount": 12.5,
             "occurred": datetime(2020, 1, 1, 12, 0, 0, 123000), "binary": b"\x00\xff",
             "big": 9007199254740993, "ratio": 1.25, "numeric_text": 12.5, "boolean_text": True,
             "items": [{"payload": "null"}, {"payload": {"z": [1, None], "a": True}}, None, "same", "same"]},
            {"_id": "r2", "note": "", "items": []},
        ]
        Path(self.temp.name, "orders.bson").write_bytes(b"".join(BSON.encode(doc) for doc in self.docs))
        self.meta = {}
        with self.connection.cursor() as cursor:
            for config in self.schema["tables"].values():
                columns = ", ".join(
                    f"{quote_identifier(info.get('renamed_to', name))} {info['sql_type']}"
                    for name, info in config["columns"].items()
                )
                cursor.execute(f"CREATE TEMPORARY TABLE {quote_identifier(config['table_name'])} ({columns})")
                cursor.execute(f"SHOW COLUMNS FROM {quote_identifier(config['table_name'])}")
                self.meta[config["table_name"]] = {
                    row["Field"]: {"type": row["Type"].split("(")[0], "column_type": row["Type"], "nullable": row["Null"] == "YES"}
                    for row in cursor.fetchall()
                }
            collection_schema = dict(self.schema, collection_name="orders")
            for doc in self.docs:
                for key, rows in create_query_data(doc, collection_schema).items():
                    execute_batch_insert(cursor, key, self.schema["tables"][key], rows)

    def snapshot(self):
        with self.connection.cursor() as cursor:
            return build_validation_snapshot(cursor, self.schema, self.temp.name, self.meta)

    def result(self, check, snapshot):
        with contextlib.redirect_stdout(io.StringIO()):
            return check(snapshot)

    def test_real_mysql_representation_roundtrip(self):
        snapshot = self.snapshot()
        for check in (check_null_missing, check_child_cardinality, check_checksums):
            self.assertTrue(self.result(check, snapshot))

    def test_real_mysql_json_null_is_not_sql_null(self):
        with self.connection.cursor() as cursor:
            cursor.execute(f"UPDATE {quote_identifier(self.child)} SET payload = NULL WHERE position = 0")
        snapshot = self.snapshot()
        self.assertFalse(self.result(check_null_missing, snapshot))
        self.assertFalse(self.result(check_checksums, snapshot))

    def test_real_mysql_duplicate_child_rows_are_detected(self):
        with self.connection.cursor() as cursor:
            cursor.execute(f"INSERT INTO {quote_identifier(self.child)} (order_ref, position, item_value) VALUES ('r1', 3, 'same')")
        snapshot = self.snapshot()
        self.assertFalse(self.result(check_child_cardinality, snapshot))
        self.assertFalse(self.result(check_checksums, snapshot))

    def test_real_mysql_decimal_corruption_is_detected(self):
        with self.connection.cursor() as cursor:
            cursor.execute(f"UPDATE {quote_identifier(self.parent)} SET amount = amount + 0.01 WHERE order_id = 'r1'")
        self.assertFalse(self.result(check_checksums, self.snapshot()))

    def reload_batch(self):
        schema = dict(self.schema, collection_name="orders")
        _process_and_insert_batch(self.connection, self.docs, schema, list(schema["tables"]))

    def test_repeated_load_does_not_duplicate_children(self):
        self.reload_batch()
        self.reload_batch()
        snapshot = self.snapshot()
        for check in (check_null_missing, check_child_cardinality, check_checksums):
            self.assertTrue(self.result(check, snapshot))

    def test_empty_array_on_rerun_removes_old_children(self):
        self.docs[0]["items"] = []
        Path(self.temp.name, "orders.bson").write_bytes(b"".join(BSON.encode(doc) for doc in self.docs))
        self.reload_batch()
        snapshot = self.snapshot()
        self.assertTrue(self.result(check_child_cardinality, snapshot))
        self.assertTrue(self.result(check_checksums, snapshot))

    def test_failed_reload_restores_original_child_rows(self):
        self.connection.commit()
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {quote_identifier(self.child)} ORDER BY id")
            before = cursor.fetchall()

        def fail_child(cursor, key, config, rows):
            if config.get("is_child"):
                raise RuntimeError("deliberate insertion failure")
            return execute_batch_insert(cursor, key, config, rows)

        with patch("etl_generic.transformer_loader.execute_batch_insert", side_effect=fail_child):
            with self.assertRaisesRegex(RuntimeError, "deliberate insertion failure"):
                self.reload_batch()
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {quote_identifier(self.child)} ORDER BY id")
            self.assertEqual(before, cursor.fetchall())


if __name__ == "__main__":
    unittest.main()
