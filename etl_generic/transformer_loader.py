import json
from decimal import Decimal
import pymysql
from etl_generic.bson_reader import read_bson_file, normalize_bson_val
from etl_generic.schema_analyzer import is_document, is_array


def _quote_identifier(name):
    return "`" + str(name).replace("`", "``") + "`"


def _is_excluded(config):
    return bool(config.get("excluded") or config.get("exclude"))


def _validate_child_source_fields(doc, table_schema):
    reserved = {"id", table_schema["parent_fk_col"]}
    if "item_index" in table_schema["columns"]:
        reserved.add("item_index")
    collisions = reserved.intersection(doc)
    if collisions:
        raise ValueError(
            f"Source child fields conflict with reserved generated columns: {sorted(collisions)}"
        )


def create_query_data(doc, schema, max_depth=2):
    """
    Extracts row dictionaries for the main table and all child tables
    from a single MongoDB document according to the inferred schema.
    Returns dict: { table_name: [list of row dicts] }
    """
    collection_name = schema["collection_name"]
    tables = schema["tables"]
    rows_by_table = {tname: [] for tname in tables.keys()}

    doc_id = str(doc.get("_id"))

    def process_doc(curr_doc, tbl_name, current_depth, parent_id):
        if not isinstance(curr_doc, dict):
            return

        tbl_info = tables[tbl_name]
        if tbl_info["is_child"] and _is_excluded(tbl_info):
            return
        row = {}

        if tbl_info["is_child"]:
            _validate_child_source_fields(curr_doc, tbl_info)
            row[tbl_info["parent_fk_col"]] = parent_id

        for key, raw_val in curr_doc.items():
            if key == "_id" and not tbl_info["is_child"]:
                row["_id"] = doc_id
                continue

            val = normalize_bson_val(raw_val)

            if is_document(val):
                if current_depth < max_depth:
                    child_tbl_name = f"{tbl_name}_{key}"
                    if child_tbl_name in tables:
                        process_doc(val, child_tbl_name, current_depth + 1, doc_id)
                else:
                    if key in tbl_info["columns"]:
                        row[key] = json.dumps(val) if val is not None else None
            elif is_array(val):
                if current_depth < max_depth:
                    child_tbl_name = f"{tbl_name}_{key}"
                    if child_tbl_name in tables:
                        child_tbl_info = tables[child_tbl_name]
                        if _is_excluded(child_tbl_info):
                            continue
                        for idx, item in enumerate(val):
                            child_row = {
                                child_tbl_info["parent_fk_col"]: doc_id,
                                "item_index": idx,
                            }
                            if is_document(item):
                                _validate_child_source_fields(item, child_tbl_info)
                                for k, v in item.items():
                                    if k in child_tbl_info["columns"]:
                                        child_row[k] = (
                                            json.dumps(v)
                                            if isinstance(v, (dict, list))
                                            else v
                                        )
                                rows_by_table[child_tbl_name].append(child_row)
                            else:
                                child_row["item_value"] = (
                                    json.dumps(item)
                                    if isinstance(item, (dict, list))
                                    else item
                                )
                                rows_by_table[child_tbl_name].append(child_row)
                else:
                    if key in tbl_info["columns"]:
                        row[key] = json.dumps(val) if val is not None else None
            else:
                if key in tbl_info["columns"]:
                    row[key] = val

        rows_by_table[tbl_name].append(row)

    process_doc(doc, collection_name, current_depth=1, parent_id=doc_id)
    return rows_by_table


def execute_batch_insert(cursor, table_name_key, table_schema, rows):
    if not rows:
        return

    if _is_excluded(table_schema):
        return

    actual_table_name = table_schema.get("table_name", table_name_key)

    # Determine active columns (excluding 'id' if child table and excluded columns)
    active_cols = []
    renamed_cols = []
    for col_key, cinfo in table_schema["columns"].items():
        if _is_excluded(cinfo):
            continue
        if col_key == "id" and table_schema.get("is_child"):
            continue
        active_cols.append(col_key)
        renamed_cols.append(cinfo.get("renamed_to", col_key))

    if not active_cols:
        return

    placeholders = ", ".join(["%s"] * len(active_cols))
    quoted_cols = ", ".join(_quote_identifier(c) for c in renamed_cols)
    # Child replacement must fail and roll back if a row cannot be inserted.
    # INSERT IGNORE would silently drop that row after deleting the old data.
    insert = "INSERT" if table_schema.get("is_child") else "INSERT IGNORE"
    query = f"{insert} INTO {_quote_identifier(actual_table_name)} ({quoted_cols}) VALUES ({placeholders})"

    params_list = []
    for r in rows:
        row_params = []
        for col_key in active_cols:
            val = r.get(col_key)
            row_params.append(val)
        params_list.append(row_params)

    cursor.executemany(query, params_list)


def run_worker_process(filepath, db_params, schema, start, limit, batch_size=500):
    """
    Algorithm 3: Transformation and Loading worker execution.
    Reads document batch, invokes create_query_data, executes batch inserts into MySQL.
    """
    conn = pymysql.connect(
        host=db_params["host"],
        port=db_params["port"],
        user=db_params["user"],
        password=db_params["password"],
        db=db_params["db"],
        autocommit=False,
        charset="utf8mb4",
    )

    try:
        tables = schema["tables"]
        main_table = schema["collection_name"]
        ordered_tables = [main_table] + [t for t in tables.keys() if t != main_table]

        doc_generator = read_bson_file(filepath, start=start, limit=limit)
        batch = []

        for doc in doc_generator:
            batch.append(doc)
            if len(batch) >= batch_size:
                _process_and_insert_batch(conn, batch, schema, ordered_tables)
                batch = []

        if batch:
            _process_and_insert_batch(conn, batch, schema, ordered_tables)

        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def _child_replacement_plan(batch, schema, batch_rows_by_table):
    """Plan replacements even for parents with empty/missing/null containers."""
    tables = schema["tables"]
    main_table = schema["collection_name"]
    parent = tables[main_table]
    children = []
    for key, config in tables.items():
        if not config.get("is_child") or _is_excluded(config):
            continue
        if config.get("parent_table") != main_table:
            raise ValueError(f"Child replacement requires a direct parent mapping: {key}")
        fk = config.get("parent_fk_col")
        fk_info = config.get("columns", {}).get(fk)
        if not fk_info or _is_excluded(fk_info):
            raise ValueError(f"Child table {key} requires an active parent FK column")
        children.append((key, config.get("table_name", key), fk_info.get("renamed_to", fk)))
    if not children:
        return None
    if _is_excluded(parent):
        raise ValueError("Active child tables require an included parent table for safe replacement")
    pk = parent.get("primary_key")
    pk_info = parent.get("columns", {}).get(pk)
    if not pk_info or _is_excluded(pk_info):
        raise ValueError(f"Parent table {main_table} requires an active primary key")
    if any(doc.get("_id") is None for doc in batch):
        raise ValueError("Source documents require a non-null _id for child replacement")
    parent_keys = [row.get(pk) for row in batch_rows_by_table[main_table]]
    if any(value is None for value in parent_keys):
        raise ValueError(f"Source documents require a non-null primary key: {pk}")
    return {
        "parent_table": parent.get("table_name", main_table),
        "parent_pk": pk_info.get("renamed_to", pk),
        "parent_pk_type": pk_info.get("sql_type", "VARCHAR(64)"),
        "parent_keys": sorted(set(parent_keys), key=str),
        # create_query_data stores the normalized document _id in child FKs.
        "child_parent_ids": sorted({str(doc["_id"]) for doc in batch}),
        "children": children,
    }


def _replace_batch_children(cursor, plan):
    if plan is None:
        return
    parent_slots = ", ".join(["%s"] * len(plan["parent_keys"]))
    pk = _quote_identifier(plan["parent_pk"])
    # Serialize overlapping reruns on the parent rows. Locks are held through
    # child deletion/insertion until the same transaction commits or rolls back.
    cursor.execute(
        f"SELECT {pk} FROM {_quote_identifier(plan['parent_table'])} "
        f"WHERE {pk} IN ({parent_slots}) ORDER BY {pk} FOR UPDATE",
        tuple(plan["parent_keys"]),
    )
    locked = cursor.fetchall()
    if len(locked) != len(plan["parent_keys"]):
        raise ValueError("Some source parent keys are absent from the target; child replacement aborted")
    numeric_pk = plan["parent_pk_type"].upper().split("(")[0].split()[0] in {
        "INT", "INTEGER", "TINYINT", "SMALLINT", "MEDIUMINT", "BIGINT",
        "DECIMAL", "NUMERIC", "FLOAT", "DOUBLE", "REAL", "BOOL", "BOOLEAN", "BIT", "YEAR",
    }

    def identity(value):
        if numeric_pk:
            return Decimal(str(int(value) if isinstance(value, bool) else value))
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)

    expected_keys = {identity(value) for value in plan["parent_keys"]}
    actual_keys = {
        identity(row[plan["parent_pk"]] if isinstance(row, dict) else row[0])
        for row in locked
    }
    if actual_keys != expected_keys:
        raise ValueError("Target parent IDs do not exactly match source parent IDs; child replacement aborted")
    # Replacing generated child IDs is unsafe when another table refers to
    # them: ON DELETE CASCADE / SET NULL could alter unrelated data.
    for _, table, _ in plan["children"]:
        cursor.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME "
            "FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE REFERENCED_TABLE_SCHEMA = DATABASE() "
            "AND REFERENCED_TABLE_NAME = %s",
            (table,),
        )
        if cursor.fetchall():
            raise ValueError(
                f"Child table {table} is referenced by foreign keys; "
                "replacement requires preserving its existing generated IDs"
            )
    child_slots = ", ".join(["%s"] * len(plan["child_parent_ids"]))
    exact_slots = ", ".join(["CAST(%s AS BINARY)"] * len(plan["child_parent_ids"]))
    for _, table, fk in plan["children"]:
        cursor.execute(
            f"DELETE FROM {_quote_identifier(table)} "
            f"WHERE {_quote_identifier(fk)} IN ({child_slots}) "
            f"AND CAST({_quote_identifier(fk)} AS BINARY) IN ({exact_slots})",
            tuple(plan["child_parent_ids"]) * 2,
        )


def _process_and_insert_batch(conn, batch, schema, ordered_tables):
    if not batch:
        return
    tables = schema["tables"]
    main_table = schema["collection_name"]
    if not ordered_tables or ordered_tables[0] != main_table:
        raise ValueError("The parent table must be loaded before its child tables")
    batch_rows_by_table = {tname: [] for tname in tables.keys()}

    for doc in batch:
        doc_rows = create_query_data(doc, schema)
        for tname, rows in doc_rows.items():
            batch_rows_by_table[tname].extend(rows)

    replacement = _child_replacement_plan(batch, schema, batch_rows_by_table)

    max_retries = 5
    for attempt in range(max_retries):
        try:
            with conn.cursor() as cursor:
                execute_batch_insert(cursor, main_table, tables[main_table], batch_rows_by_table[main_table])
                _replace_batch_children(cursor, replacement)
                for tname in ordered_tables:
                    if tname == main_table:
                        continue
                    rows = batch_rows_by_table[tname]
                    execute_batch_insert(cursor, tname, tables[tname], rows)
            conn.commit()
            break
        except pymysql.err.OperationalError as e:
            conn.rollback()
            if e.args[0] == 1213 and attempt < max_retries - 1:
                import time, random
                time.sleep(0.05 * (2 ** attempt) + random.uniform(0.01, 0.05))
            else:
                raise e
        except Exception:
            conn.rollback()
            raise
