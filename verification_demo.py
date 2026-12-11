import os
import json
from pathlib import Path

from datetime import datetime, date
from decimal import Decimal
import math

import pymysql

from etl_generic.bson_reader import read_bson_file, count_bson_file
from etl_generic.validation_checks import (
    ValidationError,
    build_validation_snapshot,
    check_child_cardinality,
    check_checksums,
    check_null_missing,
)


MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", 3307))
MYSQL_USER = os.getenv("MYSQL_USER", "admissions")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "admissions")
MYSQL_DB = os.getenv("MYSQL_DB", "admissions")

PROJECT_DIR = Path(__file__).resolve().parent

APPROVED_SCHEMA_PATH = os.getenv(
    "APPROVED_SCHEMA_PATH",
    str(PROJECT_DIR / "output_generic" / "approved_schema.json")
)

BSON_DIR = os.getenv("BSON_DIR", str(PROJECT_DIR / "rasp_db"))


# ============================================================
# CONNECTION / SCHEMA
# ============================================================

def get_connection():
    return pymysql.connect(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DB,
        cursorclass=pymysql.cursors.DictCursor,
    )


def load_approved_schema():
    if not os.path.exists(APPROVED_SCHEMA_PATH):
        print(f"[ERROR] Schema file not found: {APPROVED_SCHEMA_PATH}")
        print(
            "[HINT] The generic ETL generates approved_schema.json after "
            "schema approval (or when run with --headless)."
        )
        print("[HINT] For a first migration, run from the project directory:")
        print("  docker compose up -d mysql")
        print(
            "  python3 run_generic_etl.py --dump-dir rasp_db "
            "--db-uri mysql+pymysql://admissions:admissions@127.0.0.1:3307/admissions"
        )
        print(
            "  Open http://localhost:5000, approve the schema, "
            "and wait for the migration to finish before rerunning this validator."
        )
        print(
            "[HINT] If you already migrated with a custom --schema-output-dir, "
            "set APPROVED_SCHEMA_PATH to that run's approved_schema.json."
        )
        return None

    with open(APPROVED_SCHEMA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def get_table_configs(approved_schema):
    """
    Return the tables section from approved_schema.json.

    The actual approved schema has the structure:

        {
            "collection_name": "all_collections",
            "tables": {
                ...
            }
        }
    """
    if not approved_schema:
        return {}

    return approved_schema.get("tables", {})


def fetch_mysql_columns(cursor):
    """Fetch all MySQL table columns, types and nullability."""

    query = """
        SELECT
            TABLE_NAME,
            COLUMN_NAME,
            DATA_TYPE,
            COLUMN_TYPE,
            IS_NULLABLE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s;
    """

    cursor.execute(query, (MYSQL_DB,))

    db_schema = {}

    for row in cursor.fetchall():
        table = row["TABLE_NAME"]
        column = row["COLUMN_NAME"]

        if table not in db_schema:
            db_schema[table] = {}

        db_schema[table][column] = {
            "type": row["DATA_TYPE"].lower(),
            "column_type": row["COLUMN_TYPE"].lower(),
            "nullable": row["IS_NULLABLE"] == "YES",
        }

    return db_schema


# ============================================================
# PHASE 1: UNDERSTAND APPROVED MIGRATION
# ============================================================

def build_migration_mapping(approved_schema):
    """
    Build an internal representation of the approved migration.

    This does NOT validate data.
    It describes how the migration is supposed to work.
    """

    tables = get_table_configs(approved_schema)

    mapping = {}

    for table_name, config in tables.items():

        mapping[table_name] = {
            "table_name": config.get("table_name", table_name),
            "is_child": config.get("is_child", False),
            "parent_table": config.get("parent_table"),
            "parent_fk_col": config.get("parent_fk_col"),
            "primary_key": config.get("primary_key"),
            "record_count": config.get("record_count"),
            "columns": config.get("columns", {}),
        }

    return mapping


def print_migration_mapping(mapping):
    print("\n" + "=" * 60)
    print("PHASE 1: APPROVED MIGRATION MAPPING")
    print("=" * 60)

    if not mapping:
        print("[ERROR] No tables found in approved schema.")
        return

    parent_count = 0
    child_count = 0

    for table_name in sorted(mapping):

        info = mapping[table_name]

        if info["is_child"]:
            child_count += 1

            print(f"\nCHILD TABLE: `{table_name}`")
            print(f"Parent table : `{info['parent_table']}`")
            print(f"Parent FK    : `{info['parent_fk_col']}`")
            print(f"Primary key  : `{info['primary_key']}`")

        else:
            parent_count += 1

            print(f"\nTABLE: `{table_name}`")
            print(f"Type         : parent")
            print(f"Primary key  : `{info['primary_key']}`")

        print(f"Columns      : {len(info['columns'])}")

    print("\n" + "-" * 60)
    print(
        f"Approved schema contains {parent_count} parent table(s) "
        f"and {child_count} child table(s)."
    )


# ============================================================
# CHECK E: DATA TYPE VALIDATION
# ============================================================

def validate_type(val, mysql_type, is_nullable):
    """Check BSON-decoded value against MySQL target type."""

    if val is None:
        if not is_nullable:
            return False, "Value is NULL but column is NOT NULL"
        return True, None

    if mysql_type in [
        "varchar",
        "char",
        "text",
        "mediumtext",
        "longtext",
    ]:
        if isinstance(val, (dict, list)):
            return False, (
                f"Expected scalar string/text, "
                f"got nested {type(val).__name__}"
            )
        return True, None

    elif mysql_type in [
        "int",
        "tinyint",
        "smallint",
        "mediumint",
        "bigint",
    ]:
        if isinstance(val, bool) and mysql_type not in ["tinyint"]:
            return False, "Expected integer, received boolean"

        if not isinstance(val, (int, bool)):
            return False, (
                f"Expected integer, received "
                f"{type(val).__name__} ({val})"
            )

        return True, None

    elif mysql_type in ["decimal", "double", "float"]:
        if not isinstance(val, (int, float, Decimal)):
            return False, (
                f"Expected numeric, received "
                f"{type(val).__name__} ({val})"
            )

        return True, None

    elif mysql_type in ["datetime", "timestamp", "date"]:
        if not isinstance(val, (datetime, date, int, float, str)):
            return False, (
                f"Expected datetime-compatible type, "
                f"received {type(val).__name__}"
            )

        return True, None

    elif mysql_type == "json":
        if not isinstance(val, (dict, list, str)):
            return False, (
                f"Expected JSON-compatible structure, "
                f"received {type(val).__name__}"
            )

        return True, None

    return True, None

# ALSO IN CHECK E
def validate_bson_types(cursor, mysql_meta, approved_schema, sample_limit=500):

    print("\n" + "=" * 60)
    print("CHECK E: BSON -> MYSQL DATA TYPE COMPATIBILITY")
    print("=" * 60)

    tables = get_table_configs(approved_schema)

    if not os.path.exists(BSON_DIR):
        print(f"[ERROR] BSON directory not found: {BSON_DIR}")
        return False

    bson_files = sorted(
        f for f in os.listdir(BSON_DIR)
        if f.endswith(".bson")
    )

    has_errors = False

    for bson_file in bson_files:

        collection_name = os.path.splitext(bson_file)[0]

        # The parent table normally has the same name as the collection.
        # Find it in the approved schema.
        table_config = tables.get(collection_name)

        if not table_config:
            print(
                f"[SKIP] No approved-schema entry for "
                f"`{collection_name}`"
            )
            continue

        if table_config.get("exclude", False):
            print(f"[SKIP] Excluded collection: `{collection_name}`")
            continue

        target_table = table_config.get(
            "table_name",
            collection_name
        )

        if target_table not in mysql_meta:
            print(
                f"[ERROR] Target table `{target_table}` "
                f"not found in MySQL."
            )
            has_errors = True
            continue

        table_cols = mysql_meta[target_table]

        file_path = os.path.join(BSON_DIR, bson_file)

        mismatches = 0
        checked = 0

        for doc in read_bson_file(
            file_path,
            limit=sample_limit
        ):

            checked += 1

            for source_col, value in doc.items():

                target_col = source_col

                # Use approved column mapping if present.
                column_mappings = table_config.get(
                    "column_mappings",
                    {}
                )

                target_col = column_mappings.get(
                    source_col,
                    source_col
                )

                # Check that the target column actually exists.
                if target_col not in table_cols:
                    continue

                # Get the EXPECTED definition from approved_schema,
                # not from the actual MySQL schema.
                approved_columns = table_config.get("columns", {})
                column_config = approved_columns.get(source_col)

                if column_config is None:
                    continue

                ok, error = validate_type(
                    value,
                    column_config["type"].lower(),
                    column_config["nullable"]
                )

                if not ok:
                    mismatches += 1

                    # Limit to 5 messages.
                    if mismatches <= 5:
                        print(
                            f"[TYPE MISMATCH] "
                            f"`{target_table}`.`{target_col}` "
                            f"(source `_id`={doc.get('_id', 'N/A')}): "
                            f"{error}"
                        )

        if mismatches:
            has_errors = True
            print(
                f"[FAILED] `{collection_name}` -> "
                f"`{target_table}` "
                f"({mismatches} issue(s), {checked} sampled docs)"
            )
        else:
            print(
                f"[OK] `{collection_name}` -> "
                f"`{target_table}` "
                f"({checked} sampled docs)"
            )

    return not has_errors


# ============================================================
# CHECK A: RECORD COUNTS
# ============================================================

def validate_row_counts(cursor, mapping):

    print("\n" + "=" * 60)
    print("CHECK A: SOURCE BSON -> MYSQL RECORD COUNTS")
    print("=" * 60)

    if not os.path.exists(BSON_DIR):
        print(f"[ERROR] BSON directory not found: {BSON_DIR}")
        return False

    bson_files = sorted(
        f for f in os.listdir(BSON_DIR)
        if f.endswith(".bson")
    )

    checked = 0
    has_errors = False

    for bson_file in bson_files:

        collection_name = os.path.splitext(bson_file)[0]

        # Parent collection -> same-named target table.
        if collection_name not in mapping:
            print(
                f"[SKIP] `{collection_name}.bson` "
                f"has no approved-schema mapping."
            )
            continue

        info = mapping[collection_name]

        # Child tables do not have their own BSON file.
        if info["is_child"]:
            continue

        target_table = info["table_name"]

        file_path = os.path.join(BSON_DIR, bson_file)

        source_count = count_bson_file(file_path)

        try:
            cursor.execute(
                f"SELECT COUNT(*) AS cnt "
                f"FROM `{target_table}`"
            )

            target_count = cursor.fetchone()["cnt"]

        except pymysql.MySQLError as e:
            print(
                f"[ERROR] Could not count "
                f"`{target_table}`: {e}"
            )
            has_errors = True
            continue

        checked += 1

        if source_count == target_count:
            print(
                f"[OK] `{collection_name}.bson` -> "
                f"`{target_table}`: "
                f"{source_count} == {target_count}"
            )
        else:
            has_errors = True
            print(
                f"[MISMATCH] `{collection_name}.bson` -> "
                f"`{target_table}`: "
                f"source={source_count}, "
                f"target={target_count}, "
                f"diff={target_count - source_count:+}"
            )

    print(
        f"\nChecked {checked} parent collection/table pair(s)."
    )

    print(
        "Child tables are skipped here because their rows are "
        "generated from nested/array data rather than from a "
        "separate BSON collection."
    )

    return not has_errors

# ============================================================
# CHECK B: VALIDATE PKs AND IDs
# ============================================================


def validate_primary_keys(approved_schema, conn):
    print("\n" + "=" * 60)
    print("CHECK B: PRIMARY KEY / ID COMPARISON")
    print("=" * 60)

    tables = get_table_configs(approved_schema)
    cursor = conn.cursor()

    total_checked = 0
    total_missing = 0
    total_extra = 0

    for table_name, config in tables.items():

        # Child tables do not have a direct BSON collection.
        if config.get("is_child", False):
            continue

        bson_path = os.path.join(BSON_DIR, f"{table_name}.bson")

        if not os.path.exists(bson_path):
            print(f"[SKIP] `{table_name}`: BSON file not found")
            continue

        source_pk = config.get("primary_key")

        if not source_pk:
            print(f"[SKIP] `{table_name}`: no primary key defined")
            continue

        # Find the corresponding MySQL column.
        columns = config.get("columns", {})

        column_config = columns.get(source_pk)

        if column_config is None:
            print(
                f"[SKIP] `{table_name}`: "
                f"PK `{source_pk}` not found in approved columns"
            )
            continue

        target_pk = column_config.get("renamed_to", source_pk)

        # ------------------------------------------------------------
        # Read source BSON IDs
        # ------------------------------------------------------------
        source_ids = set()

        for doc in read_bson_file(bson_path):
            if source_pk in doc and doc[source_pk] is not None:
                source_ids.add(str(doc[source_pk]))

        # ------------------------------------------------------------
        # Read target MySQL IDs
        # ------------------------------------------------------------
        cursor.execute(
            f"SELECT `{target_pk}` FROM `{table_name}`"
        )

        target_ids = {
            str(row[target_pk])
            for row in cursor.fetchall()
            if row[target_pk] is not None
        }

        # ------------------------------------------------------------
        # Compare
        # ------------------------------------------------------------
        missing_in_mysql = source_ids - target_ids
        extra_in_mysql = target_ids - source_ids

        total_checked += 1
        total_missing += len(missing_in_mysql)
        total_extra += len(extra_in_mysql)

        if not missing_in_mysql and not extra_in_mysql:
            print(
                f"[OK] `{table_name}`: "
                f"{len(source_ids)} source IDs == "
                f"{len(target_ids)} MySQL IDs"
            )
            print(
                f"Source PK: `{source_pk}` -> MySQL `{target_pk}`"
            )
        else:
            print(f"[FAIL] `{table_name}`")

            print(f"Source PK : `{source_pk}`"
                f"-> MySQL `{target_pk}`"
            )

            print(f"Missing in MySQL: {len(missing_in_mysql)}")

            if missing_in_mysql:
                print(f"Examples: "
                    f"{list(missing_in_mysql)[:5]}"
                )

            print(
                f"Extra in MySQL: {len(extra_in_mysql)}"
            )

            if extra_in_mysql:
                print(
                    f"Examples: "
                    f"{list(extra_in_mysql)[:5]}"
                )

    cursor.close()

    print()
    print(f"Checked {total_checked} parent collection/table pair(s).")

    if total_missing == 0 and total_extra == 0:
        print("[ALL PRIMARY KEYS MATCH]")
        return True

    print(
        f"[PRIMARY KEY MISMATCH] "
        f"{total_missing} missing, {total_extra} extra"
    )

    return False


# ============================================================
# CHECK C: FIELD-LEVEL DATA COMPARISON
# ============================================================

def normalize_value(value):
    """
    Normalize values so equivalent BSON/MySQL representations
    can be compared.
    """
    if value is None:
        return None

    if isinstance(value, bool):
        return bool(value)

    if isinstance(value, (int, float, Decimal)):
        return value

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, (dict, list)):
        return json.dumps(
            value,
            sort_keys=True,
            default=str
        )

    return str(value)


def values_equal(source_value, target_value):
    """
    Compare a BSON value with its MySQL representation.
    """
    return normalize_value(source_value) == normalize_value(target_value)


def validate_field_values(cursor, approved_schema, sample_limit=500):
    """
    Compare source BSON values against corresponding MySQL values,
    row-by-row and column-by-column.

    Uses the approved schema to determine:
      - source collection -> target table
      - source field -> target column
      - source PK -> target PK
    """

    print("\n" + "=" * 60)
    print("CHECK C: FIELD-LEVEL DATA COMPARISON")
    print("=" * 60)

    tables = get_table_configs(approved_schema)

    if not os.path.exists(BSON_DIR):
        print(f"[ERROR] BSON directory not found: {BSON_DIR}")
        return False

    bson_files = sorted(
        f for f in os.listdir(BSON_DIR)
        if f.endswith(".bson")
    )

    total_mismatches = 0

    for bson_file in bson_files:

        collection_name = os.path.splitext(bson_file)[0]

        table_config = tables.get(collection_name)

        if not table_config:
            print(
                f"[SKIP] No approved-schema entry for "
                f"`{collection_name}`"
            )
            continue

        # Child tables don't have their own BSON documents.
        if table_config.get("is_child", False):
            continue

        if table_config.get("exclude", False):
            print(
                f"[SKIP] Excluded collection: "
                f"`{collection_name}`"
            )
            continue

        target_table = table_config.get(
            "table_name",
            collection_name
        )

        source_pk = table_config.get("primary_key")

        if not source_pk:
            print(
                f"[SKIP] `{collection_name}`: "
                f"no primary key defined"
            )
            continue

        columns = table_config.get("columns", {})

        pk_config = columns.get(source_pk)

        if pk_config is None:
            print(
                f"[SKIP] `{collection_name}`: "
                f"PK `{source_pk}` not found in approved columns"
            )
            continue

        target_pk = pk_config.get(
            "renamed_to",
            source_pk
        )

        file_path = os.path.join(
            BSON_DIR,
            bson_file
        )

        mismatches = 0
        checked_docs = 0
        checked_cells = 0

        for doc in read_bson_file(
            file_path,
            limit=sample_limit
        ):

            if source_pk not in doc:
                continue

            source_id = doc[source_pk]

            # Find the corresponding MySQL row.
            cursor.execute(
                f"""
                SELECT *
                FROM `{target_table}`
                WHERE `{target_pk}` = %s
                """,
                (source_id,)
            )

            target_row = cursor.fetchone()

            if target_row is None:
                # Check B should normally catch this.
                # We don't duplicate the full PK check here.
                continue

            checked_docs += 1

            for source_col, source_value in doc.items():

                column_config = columns.get(source_col)

                if column_config is None:
                    continue

                # Respect excluded columns.
                if column_config.get("exclude", False):
                    continue

                target_col = column_config.get(
                    "renamed_to",
                    source_col
                )

                if target_col not in target_row:
                    continue

                target_value = target_row[target_col]

                checked_cells += 1

                if not values_equal(
                    source_value,
                    target_value
                ):
                    mismatches += 1
                    total_mismatches += 1

                    if mismatches <= 5:
                        print(
                            f"[VALUE MISMATCH] "
                            f"`{target_table}`."
                            f"`{target_col}` "
                            f"(source `{source_pk}`="
                            f"{source_id})"
                        )
                        print(
                            f"Source: {source_value!r}"
                        )
                        print(
                            f"Target: {target_value!r}"
                        )

        if mismatches:
            print(
                f"[FAILED] `{collection_name}` -> "
                f"`{target_table}` "
                f"({mismatches} cell mismatch(es), "
                f"{checked_docs} sampled docs, "
                f"{checked_cells} cells checked)"
            )
        else:
            print(
                f"[OK] `{collection_name}` -> "
                f"`{target_table}` "
                f"({checked_docs} sampled docs, "
                f"{checked_cells} cells checked)"
            )

    print()
    if total_mismatches == 0:
        print("[ALL FIELD VALUES MATCH]")
    else:
        print(
            f"[FIELD-LEVEL VALIDATION FAILED] "
            f"{total_mismatches} total cell mismatch(es)"
        )

    return total_mismatches == 0


# ============================================================
# CHECK H: AGGREGATE VALIDATION
# ============================================================

def validate_aggregates(cursor, approved_schema):
    """
    Compare numeric aggregates between source BSON and MySQL.

    Eligible columns are discovered from the approved schema.
    Parent tables only; child tables require separate handling
    because their data comes from nested BSON structures.

    Checks:
      - Non-NULL count
      - SUM
      - MIN
      - MAX
    """

    print("\n" + "=" * 60)
    print("CHECK H: AGGREGATE VALIDATION")
    print("=" * 60)

    tables = get_table_configs(approved_schema)

    if not os.path.exists(BSON_DIR):
        print(f"[ERROR] BSON directory not found: {BSON_DIR}")
        return False

    # SQL types that can meaningfully support numeric aggregates.
    numeric_sql_types = {
        "tinyint", "smallint", "mediumint", "int", "integer",
        "bigint", "decimal", "numeric", "float", "double", "real"
    }

    total_checked = 0
    total_failed = 0

    def to_number(value):
        """Convert a supported BSON numeric value without bools."""
        if value is None or isinstance(value, bool):
            return None

        if isinstance(value, (int, float, Decimal)):
            if isinstance(value, float) and not math.isfinite(value):
                return None
            return value

        return None

    def aggregates_match(source_value, target_value):
        """Compare numbers without coercing large integers to float."""
        if source_value is None or target_value is None:
            return source_value is None and target_value is None

        if isinstance(source_value, float) or isinstance(target_value, float):
            return math.isclose(
                float(source_value),
                float(target_value),
                rel_tol=1e-9,
                abs_tol=1e-9
            )

        return source_value == target_value

    for collection_name, config in sorted(tables.items()):

        # Child tables have no direct BSON collection file.
        if config.get("is_child", False):
            continue

        if config.get("exclude", False):
            continue

        bson_path = os.path.join(
            BSON_DIR, f"{collection_name}.bson"
        )

        if not os.path.exists(bson_path):
            continue

        target_table = config.get("table_name", collection_name)
        columns = config.get("columns", {})

        # Discover eligible columns from the approved schema.
        eligible_columns = []

        for source_col, col_config in columns.items():

            if col_config.get("exclude", False):
                continue

            sql_type = str(
                col_config.get("sql_type", "")
            ).lower().split("(")[0].strip()

            # Avoid treating booleans as numeric measures.
            logical_type = str(
                col_config.get("type", "")
            ).lower()

            if sql_type not in numeric_sql_types:
                continue

            if logical_type in {"bool", "boolean"}:
                continue

            target_col = col_config.get("renamed_to", source_col)

            eligible_columns.append(
                (source_col, target_col)
            )

        if not eligible_columns:
            continue

        # Collect source values for the eligible fields.
        source_values = {
            source_col: []
            for source_col, _ in eligible_columns
        }

        for doc in read_bson_file(bson_path):
            for source_col, _ in eligible_columns:
                value = to_number(doc.get(source_col))
                if value is not None:
                    source_values[source_col].append(value)

        print(f"\nTABLE: `{collection_name}` -> `{target_table}`")

        for source_col, target_col in eligible_columns:

            try:
                cursor.execute(
                    f"""
                    SELECT
                        COUNT(`{target_col}`) AS non_null_count,
                        SUM(`{target_col}`) AS total_sum,
                        MIN(`{target_col}`) AS minimum,
                        MAX(`{target_col}`) AS maximum
                    FROM `{target_table}`
                    """
                )
                target_agg = cursor.fetchone()

            except Exception as exc:
                total_failed += 1
                print(
                    f"[ERROR] `{target_table}`.`{target_col}`: "
                    f"could not calculate target aggregates: {exc}"
                )
                continue

            values = source_values[source_col]

            source_agg = {
                "non_null_count": len(values),
                "total_sum": sum(values) if values else None,
                "minimum": min(values) if values else None,
                "maximum": max(values) if values else None,
            }

            # MySQL returns Decimal for many DECIMAL aggregates.
            mismatches = []

            for metric in (
                "non_null_count",
                "total_sum",
                "minimum",
                "maximum"
            ):
                source_result = source_agg[metric]
                target_result = target_agg[metric]

                if not aggregates_match(source_result, target_result):
                    mismatches.append(
                        f"{metric}: source={source_result!r}, "
                        f"target={target_result!r}"
                    )

            total_checked += 1

            if mismatches:
                total_failed += 1
                print(
                    f"[AGGREGATE MISMATCH] "
                    f"`{target_table}`.`{target_col}`"
                )
                for mismatch in mismatches:
                    print(f"    {mismatch}")
            else:
                print(
                    f"[OK] `{target_table}`.`{target_col}` "
                    f"(count, sum, min, max match)"
                )

    print("\n" + "-" * 60)
    print(f"Numeric columns checked: {total_checked}")
    print(f"Columns with mismatches/errors: {total_failed}")

    if total_failed == 0:
        print("[AGGREGATE VALIDATION PASSED]")
        return True

    print("[AGGREGATE VALIDATION FAILED]")
    return False

# ============================================================
# CHECK G: FOREIGN KEYS
# ============================================================

def validate_foreign_keys_and_relationships(cursor):

    print("\n" + "=" * 60)
    print("CHECK G: FOREIGN KEYS & REFERENTIAL INTEGRITY")
    print("=" * 60)

    fk_query = """
        SELECT
            TABLE_NAME,
            COLUMN_NAME,
            REFERENCED_TABLE_NAME,
            REFERENCED_COLUMN_NAME
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE
            TABLE_SCHEMA = %s
            AND REFERENCED_TABLE_NAME IS NOT NULL;
    """

    cursor.execute(fk_query, (MYSQL_DB,))
    foreign_keys = cursor.fetchall()

    if not foreign_keys:
        print("[INFO] No foreign-key constraints found.")
        return True

    violations = 0

    for fk in foreign_keys:

        child_table = fk["TABLE_NAME"]
        child_col = fk["COLUMN_NAME"]
        parent_table = fk["REFERENCED_TABLE_NAME"]
        parent_col = fk["REFERENCED_COLUMN_NAME"]

        query = f"""
            SELECT COUNT(*) AS orphan_count
            FROM `{child_table}` child
            LEFT JOIN `{parent_table}` parent
                ON child.`{child_col}` = parent.`{parent_col}`
            WHERE
                child.`{child_col}` IS NOT NULL
                AND parent.`{parent_col}` IS NULL;
        """

        cursor.execute(query)

        orphan_count = cursor.fetchone()["orphan_count"]

        if orphan_count > 0:
            violations += 1

            print(
                f"[FK VIOLATION] "
                f"`{child_table}`.`{child_col}` -> "
                f"`{parent_table}`.`{parent_col}`: "
                f"{orphan_count} orphaned row(s)"
            )
        else:
            print(
                f"[PASS] "
                f"`{child_table}`.`{child_col}` -> "
                f"`{parent_table}`.`{parent_col}`"
            )

    if violations == 0:
        print("[ALL FK CONSTRAINTS VALID]")
    else:
        print(
            f"[FAILED] {violations} FK relationship(s) "
            f"have violations."
        )

    return violations == 0


# ============================================================
# FULL-DATA CHECKS D / F / I
# ============================================================


def _full_data_snapshot(cursor, approved_schema):
    return build_validation_snapshot(
        cursor, approved_schema, BSON_DIR, fetch_mysql_columns(cursor)
    )


def validate_null_missing_semantics(cursor, approved_schema, snapshot=None):
    if snapshot is None:
        snapshot = _full_data_snapshot(cursor, approved_schema)
    return check_null_missing(snapshot)


def validate_child_cardinality(cursor, approved_schema, snapshot=None):
    if snapshot is None:
        snapshot = _full_data_snapshot(cursor, approved_schema)
    return check_child_cardinality(snapshot)


def validate_checksums(cursor, approved_schema, snapshot=None):
    if snapshot is None:
        snapshot = _full_data_snapshot(cursor, approved_schema)
    return check_checksums(snapshot)


# ============================================================
# MAIN
# ============================================================

def main():

    print("=" * 60)
    print("MIGRATION DATA VALIDATOR")
    print("=" * 60)

    approved_schema = load_approved_schema()

    if approved_schema is None:
        return 1

    # Phase 1: understand the approved transformation.
    mapping = build_migration_mapping(approved_schema)

    print_migration_mapping(mapping)

    conn = get_connection()

    try:
        with conn.cursor() as cursor:

            mysql_meta = fetch_mysql_columns(cursor)

            # D/F/I share a full scan of the source projection and target data.
            # A failed scan is an error, never a successful zero-row comparison.
            try:
                snapshot = build_validation_snapshot(
                    cursor, approved_schema, BSON_DIR, mysql_meta,
                    progress=lambda message: print(f"[SCAN] {message}", flush=True),
                )
            except ValidationError as exc:
                print(f"[ERROR] Checks D/F/I could not be completed: {exc}")
                return 1

            # Check A
            row_counts_ok = validate_row_counts(cursor, mapping)

            # Check B
            pk_ok = validate_primary_keys(approved_schema, conn)

            # Check C
            field_values_ok = validate_field_values(
                cursor,
                approved_schema,
                sample_limit=500
            )

            # Check D
            null_ok = validate_null_missing_semantics(cursor, approved_schema, snapshot)

            # Check E - Data type compatibility
            types_ok = validate_bson_types(
                cursor, mysql_meta, approved_schema, sample_limit=500
            )

            # Check F
            cardinality_ok = validate_child_cardinality(cursor, approved_schema, snapshot)

            # Check G
            foreign_keys_ok = validate_foreign_keys_and_relationships(cursor)

            # Check H
            aggregates_ok = validate_aggregates(cursor, approved_schema)

            # Check I
            checksums_ok = validate_checksums(cursor, approved_schema, snapshot)

            checks_passed = (
                row_counts_ok,
                pk_ok,
                field_values_ok,
                null_ok,
                types_ok,
                cardinality_ok,
                foreign_keys_ok,
                aggregates_ok,
                checksums_ok,
            )
            return 0 if all(checks_passed) else 1

    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
