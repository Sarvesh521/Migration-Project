from unittest.mock import MagicMock, patch
from decimal import Decimal
import unittest

import pymysql

from etl_generic.process_initiator import ProcessInitiator
from etl_generic.transformer_loader import _process_and_insert_batch, create_query_data
from test_validation_checks import fixture_schema


class BatchReplacementTests(unittest.TestCase):
    def setUp(self):
        self.schema = dict(fixture_schema(), collection_name="orders")
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.locked_parents = [{"order_id": "p1"}, {"order_id": "p2"}, {"order_id": "p3"}]
        self.inbound_references = []
        self.cursor.fetchall.side_effect = lambda: (
            self.inbound_references
            if "information_schema.KEY_COLUMN_USAGE" in self.cursor.execute.call_args.args[0]
            else self.locked_parents
        )
        self.batch = [
            {"_id": "p1", "items": ["a", "a"]},
            {"_id": "p2", "items": []},
            {"_id": "p3", "items": None},
        ]

    def run_batch(self):
        _process_and_insert_batch(self.connection, self.batch, self.schema, list(self.schema["tables"]))

    def test_all_source_parents_are_replaced_including_empty_and_null_arrays(self):
        self.run_batch()
        deletes = [call for call in self.cursor.execute.call_args_list if call.args[0].startswith("DELETE")]
        self.assertEqual(len(deletes), 2)
        self.assertIn("`order_ref` IN (%s, %s, %s)", deletes[0].args[0])
        self.assertEqual(deletes[0].args[1][:3], ("p1", "p2", "p3"))
        self.connection.commit.assert_called_once()
        self.connection.rollback.assert_not_called()

    def test_child_inserts_are_strict(self):
        self.run_batch()
        queries = [call.args[0] for call in self.cursor.executemany.call_args_list]
        self.assertTrue(queries[0].startswith("INSERT IGNORE INTO `sales`"))
        self.assertTrue(queries[1].startswith("INSERT INTO `lines`"))

    def test_insertion_failure_rolls_back_child_deletion(self):
        self.cursor.executemany.side_effect = [None, pymysql.IntegrityError(1048, "bad child")]
        with self.assertRaises(pymysql.IntegrityError):
            self.run_batch()
        self.connection.rollback.assert_called_once()
        self.connection.commit.assert_not_called()

    def test_deadlock_retries_the_whole_batch(self):
        self.cursor.executemany.side_effect = [pymysql.OperationalError(1213, "deadlock"), None, None]
        with patch("time.sleep"):
            self.run_batch()
        self.connection.rollback.assert_called_once()
        self.connection.commit.assert_called_once()

    def test_missing_target_parent_aborts_before_deletion(self):
        self.locked_parents = []
        with self.assertRaisesRegex(ValueError, "parent keys are absent"):
            self.run_batch()
        self.assertFalse(any(call.args[0].startswith("DELETE") for call in self.cursor.execute.call_args_list))
        self.connection.rollback.assert_called_once()

    def test_collation_alias_parent_is_rejected_before_deleting_children(self):
        self.locked_parents[0]["order_id"] = "P1"
        with self.assertRaisesRegex(ValueError, "exact.*parent|parent.*exact"):
            self.run_batch()
        self.assertFalse(any(call.args[0].startswith("DELETE") for call in self.cursor.execute.call_args_list))
        self.connection.rollback.assert_called_once()

    def test_default_worker_tuple_cursor_is_supported(self):
        self.locked_parents = [("p1",), ("p2",), ("p3",)]
        self.run_batch()
        self.connection.commit.assert_called_once()

    def test_numeric_parent_keys_allow_equivalent_database_scale(self):
        self.schema["tables"]["orders"]["columns"]["_id"]["sql_type"] = "DECIMAL(10,2) PRIMARY KEY"
        self.batch = [{"_id": value, "items": []} for value in (1, 2, 3)]
        self.locked_parents = [(Decimal("1.00"),), (Decimal("2.00"),), (Decimal("3.00"),)]
        self.run_batch()
        self.connection.commit.assert_called_once()

    def test_inbound_child_references_abort_replacement(self):
        self.inbound_references = [{"TABLE_SCHEMA": "demo", "TABLE_NAME": "shipments", "COLUMN_NAME": "item_id"}]
        with self.assertRaisesRegex(ValueError, "referenced|references"):
            self.run_batch()
        self.assertFalse(any(call.args[0].startswith("DELETE") for call in self.cursor.execute.call_args_list))
        self.connection.rollback.assert_called_once()

    def test_child_fk_deletion_requires_binary_exact_identity(self):
        self.run_batch()
        delete = next(call for call in self.cursor.execute.call_args_list if call.args[0].startswith("DELETE"))
        self.assertIn("CAST(`order_ref` AS BINARY)", delete.args[0])
        self.assertEqual(delete.args[1][3:], ("p1", "p2", "p3"))

    def test_source_array_fields_cannot_overwrite_generated_identity(self):
        for reserved in ("item_index", "orders_id", "id"):
            with self.subTest(field=reserved), self.assertRaisesRegex(ValueError, "reserved|generated"):
                create_query_data({"_id": "p1", "items": [{reserved: 0}, {reserved: 0}]}, self.schema)

    def test_source_object_fields_cannot_overwrite_generated_identity(self):
        for reserved in ("orders_id", "id"):
            with self.subTest(field=reserved), self.assertRaisesRegex(ValueError, "reserved|generated"):
                create_query_data({"_id": "p1", "meta": {reserved: "wrong"}}, self.schema)

    def test_excluded_child_payload_does_not_require_generated_field_validation(self):
        self.schema["tables"]["orders_items"]["excluded"] = True
        rows = create_query_data({"_id": "p1", "items": [{"item_index": 0}]}, self.schema)
        self.assertEqual(rows["orders_items"], [])
        self.assertEqual(rows["orders"][0]["_id"], "p1")

    def test_missing_source_id_aborts_before_database_writes(self):
        self.batch[0].pop("_id")
        with self.assertRaisesRegex(ValueError, "non-null _id"):
            self.run_batch()
        self.cursor.executemany.assert_not_called()

    def test_excluded_child_table_is_not_replaced(self):
        self.schema["tables"]["orders_items"]["excluded"] = True
        self.run_batch()
        queries = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertFalse(any("DELETE FROM `lines`" in query for query in queries))

    def test_missing_fk_mapping_aborts_before_database_writes(self):
        self.schema["tables"]["orders_items"]["columns"]["orders_id"]["excluded"] = True
        with self.assertRaisesRegex(ValueError, "active parent FK"):
            self.run_batch()
        self.cursor.executemany.assert_not_called()

    def test_empty_batch_has_no_database_effects(self):
        self.batch = []
        self.run_batch()
        self.connection.cursor.assert_not_called()


class WorkerFailureTests(unittest.TestCase):
    def test_failed_worker_prevents_success_report(self):
        workers = [MagicMock(exitcode=0), MagicMock(exitcode=1)]
        with patch("etl_generic.process_initiator.count_bson_file", return_value=4), \
                patch("etl_generic.process_initiator.Process", side_effect=workers):
            initiator = ProcessInitiator("mysql://u:p@localhost/db", num_workers=2)
            with self.assertRaisesRegex(RuntimeError, "ETL worker failure"):
                initiator.start_etl_for_file("orders.bson", "orders", {})
        for worker in workers:
            worker.join.assert_called_once()


if __name__ == "__main__":
    unittest.main()
