"""Full-data migration checks shared by D, F and I.

Source rows use the same projection as the loader. Both absent fields and
explicit nulls are bound as SQL NULL by execute_batch_insert; their source
counts remain separate here. Database-generated child IDs are not source data.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from etl_generic.bson_reader import normalize_bson_val, read_bson_file
from etl_generic.transformer_loader import create_query_data


NUMERIC_TYPES = frozenset({
    "tinyint", "smallint", "mediumint", "int", "integer", "bigint", "decimal", "numeric",
    "float", "double", "real", "bool", "boolean", "bit", "year",
})
TEXT_TYPES = frozenset({"char", "varchar", "tinytext", "text", "mediumtext", "longtext", "enum", "set"})
BINARY_TYPES = frozenset({"binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"})
DATE_TYPES = frozenset({"date", "datetime", "timestamp"})
SUPPORTED_TYPES = NUMERIC_TYPES | TEXT_TYPES | BINARY_TYPES | DATE_TYPES | {"json", "time"}


class ValidationError(ValueError):
    """The requested comparison cannot be completed reliably."""


def quote_identifier(name):
    return "`" + str(name).replace("`", "``") + "`"


def is_excluded(config):
    return bool(config.get("excluded") or config.get("exclude"))


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _number_text(value):
    if isinstance(value, bool):
        value = int(value)
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError(f"Invalid numeric value {value!r}") from exc
    if not number.is_finite():
        raise ValidationError("Non-finite numbers cannot be checksummed as SQL numbers")
    # Decimal.normalize() can round large integers under the current context.
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if number == 0 else text


def _json_value(value):
    """Tag JSON values so SQL NULL, JSON null, strings and numbers differ."""
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["boolean", value]
    if isinstance(value, (int, float, Decimal)):
        return ["number", _number_text(value)]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, list):
        return ["array", [_json_value(item) for item in value]]
    if isinstance(value, dict):
        return ["object", [[key, _json_value(value[key])] for key in sorted(value)]]
    raise ValidationError(f"Unsupported JSON value: {type(value).__name__}")


@lru_cache(maxsize=256)
def _sql_kind(sql_type):
    match = re.match(r"\s*([a-z]+)", sql_type.lower())
    kind = match.group(1) if match else ""
    if kind not in SUPPORTED_TYPES:
        raise ValidationError(f"Unsupported SQL type for checksums: {sql_type!r}")
    return kind


def canonical_value(value, sql_type):
    """Normalize equivalent SQL/Python representations without rounding data.

    Text stays text (including whitespace and empty strings). Numeric scale
    and JSON object key order are representation details; array order and
    datetime fractional precision remain significant.
    """
    kind = _sql_kind(sql_type)
    if value is None:
        return ["sql_null"]
    if kind in NUMERIC_TYPES:
        if kind == "bit" and isinstance(value, bytes):
            value = int.from_bytes(value, "big")
        return ["number", _number_text(value)]
    if kind in TEXT_TYPES:
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        if isinstance(value, bool):
            value = int(value)
        return ["text", str(value)]
    if kind in BINARY_TYPES:
        if isinstance(value, str):
            value = value.encode("utf-8")
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise ValidationError(f"Invalid binary value: {type(value).__name__}")
        return ["binary", bytes(value).hex()]
    if kind == "json":
        if isinstance(value, (str, bytes, bytearray)):
            try:
                value = json.loads(value, parse_float=Decimal)
            except (ValueError, TypeError) as exc:
                raise ValidationError("Invalid JSON in checksum input") from exc
        return ["json", _json_value(value)]
    if kind in DATE_TYPES:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value) if kind != "date" else date.fromisoformat(value)
            except ValueError as exc:
                raise ValidationError(f"Invalid {kind} value: {value!r}") from exc
        if kind == "date" and isinstance(value, datetime):
            value = value.date()
        if kind == "date" and isinstance(value, date):
            return ["date", value.isoformat()]
        if isinstance(value, date) and not isinstance(value, datetime):
            value = datetime.combine(value, time())
        if not isinstance(value, datetime):
            raise ValidationError(f"Invalid {kind} value: {value!r}")
        return ["datetime", value.isoformat(sep=" ", timespec="microseconds")]
    if kind == "time":
        if isinstance(value, time):
            value = timedelta(hours=value.hour, minutes=value.minute,
                              seconds=value.second, microseconds=value.microsecond)
        elif isinstance(value, str):
            match = re.fullmatch(r"(-?)(\d+):(\d{2}):(\d{2})(?:\.(\d{1,6}))?", value)
            if not match or int(match[3]) > 59 or int(match[4]) > 59:
                raise ValidationError(f"Invalid time value: {value!r}")
            value = timedelta(hours=int(match[2]), minutes=int(match[3]),
                              seconds=int(match[4]), microseconds=int((match[5] or "").ljust(6, "0"))) * (-1 if match[1] else 1)
        if not isinstance(value, timedelta):
            raise ValidationError(f"Invalid time value: {value!r}")
        return ["time_microseconds", (value.days * 86400 + value.seconds) * 1000000 + value.microseconds]
    raise ValidationError(f"Unsupported SQL type for checksums: {sql_type!r}")


@dataclass(frozen=True)
class Column:
    source: str
    target: str
    sql_type: str
    nullable: bool


@dataclass
class RowStatistics:
    count: int = 0
    null_profiles: Counter = field(default_factory=Counter)
    row_hashes: Counter = field(default_factory=Counter)
    parent_counts: Counter = field(default_factory=Counter)
    positions: Counter = field(default_factory=Counter)
    missing: Counter = field(default_factory=Counter)
    explicit_null: Counter = field(default_factory=Counter)
    required_null: Counter = field(default_factory=Counter)


@dataclass
class TableComparison:
    key: str
    target: str
    columns: list
    identity: list
    parent_fk: str = None
    item_index: str = None
    expected: RowStatistics = field(default_factory=RowStatistics)
    actual: RowStatistics = field(default_factory=RowStatistics)

    def observe(self, row, source):
        stats = self.expected if source else self.actual
        canonical = {}
        mask = 0
        for index, column in enumerate(self.columns):
            key = column.source if source else column.target
            if not source and key not in row:
                raise ValidationError(f"Target column {self.target}.{key} is absent")
            value = row.get(key)
            if source:
                if key not in row:
                    stats.missing[column.target] += 1
                elif value is None:
                    stats.explicit_null[column.target] += 1
            if value is None:
                mask |= 1 << index
                if not column.nullable:
                    stats.required_null[column.target] += 1
            try:
                canonical[column.source] = canonical_value(value, column.sql_type)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ValidationError(f"{self.target}.{column.target}: {exc}") from exc
        identity = _json_bytes([canonical[key] for key in self.identity])
        stats.null_profiles[(identity, mask)] += 1
        payload = [[column.target, canonical[column.source]] for column in self.columns]
        stats.row_hashes[hashlib.sha256(_json_bytes(payload)).digest()] += 1
        if self.parent_fk:
            parent = _json_bytes(canonical[self.parent_fk])
            stats.parent_counts[parent] += 1
            if self.item_index:
                stats.positions[(parent, _json_bytes(canonical[self.item_index]))] += 1
        stats.count += 1


@dataclass
class ValidationSnapshot:
    tables: dict


def _root_key(key, tables):
    seen = set()
    while tables[key].get("is_child"):
        if key in seen:
            raise ValidationError(f"Cycle in approved table hierarchy at {key}")
        seen.add(key)
        parent = tables[key].get("parent_table")
        if parent not in tables:
            raise ValidationError(f"Missing parent schema for {key}: {parent!r}")
        key = parent
    return key


def _source_projection(doc, collection_schema, all_tables):
    projected = create_query_data(doc, collection_schema)
    root = collection_schema["collection_name"]
    row = projected[root][0]
    for name, value in doc.items():
        if name not in all_tables[root]["columns"] or not isinstance(value, (dict, list)):
            continue
        child = all_tables.get(f"{root}_{name}")
        if child is None or child.get("array_strategy") == "json_column":
            # Explicit inline mappings must retain their source value. If the
            # loader dropped it, D/I should detect the resulting NULL/data loss.
            row[name] = json.dumps(normalize_bson_val(value))
    # The loader stringifies a missing/null _id as 'None'. D must expose that
    # invalid source key instead of accepting the resulting string.
    if doc.get("_id") is None:
        if "_id" in doc:
            row["_id"] = None
        else:
            row.pop("_id", None)
    return projected


def build_validation_snapshot(cursor, approved_schema, bson_dir, mysql_meta, progress=None):
    """Read each source collection once and each active target table once.

    Store row digests and null-state masks, rather than whole documents. A
    missing input/table/column or failed scan raises, never becomes a pass.
    """
    tables = approved_schema.get("tables", {})
    comparisons = {}
    roots = {}
    for key, config in tables.items():
        if is_excluded(config):
            continue
        target = config.get("table_name", key)
        if any(table.target == target for table in comparisons.values()):
            raise ValidationError(f"Multiple approved tables map to target {target!r}")
        if target not in mysql_meta:
            raise ValidationError(f"Target table {target!r} is missing")
        columns = []
        for source_col, info in config.get("columns", {}).items():
            if is_excluded(info) or (config.get("is_child") and source_col == "id"):
                continue
            target_col = info.get("renamed_to", source_col)
            if target_col not in mysql_meta[target]:
                raise ValidationError(f"Target column {target}.{target_col} is missing")
            actual = mysql_meta[target][target_col]
            declared_type = info.get("sql_type", "")
            nullable = not (info.get("nullable") is False
                            or re.search(r"\b(?:NOT\s+NULL|PRIMARY\s+KEY)\b", declared_type, re.I)
                            or actual.get("nullable") is False)
            columns.append(Column(source_col, target_col,
                                  actual.get("column_type") or actual["type"], nullable))
        columns.sort(key=lambda column: column.target)
        if not columns:
            raise ValidationError(f"No source-backed active columns for {key}")
        if len({column.target for column in columns}) != len(columns):
            raise ValidationError(f"Duplicate target column names in {key}")
        active = {column.source for column in columns}
        parent_fk = config.get("parent_fk_col") if config.get("is_child") else None
        if config.get("is_child"):
            if parent_fk not in active:
                raise ValidationError(f"Child table {key} needs an active parent_fk_col")
            identity = [parent_fk]
            item_index = "item_index" if "item_index" in active else None
            if item_index:
                identity.append(item_index)
        else:
            primary_key = config.get("primary_key")
            if primary_key not in active:
                raise ValidationError(f"Parent table {key} needs an active primary key")
            identity = [primary_key]
            item_index = None
        comparisons[key] = TableComparison(key, target, columns, identity, parent_fk, item_index)
        roots[key] = _root_key(key, tables)
    if not comparisons:
        raise ValidationError("No active tables to validate in the approved schema")

    dump_path = Path(bson_dir)
    files = [dump_path] if dump_path.is_file() else sorted(dump_path.rglob("*.bson"))
    by_name = {}
    for path in files:
        if path.stem in by_name:
            raise ValidationError(f"Ambiguous source collection {path.stem!r}: multiple BSON files")
        by_name[path.stem] = path
    for root in sorted(set(roots.values())):
        if root not in by_name:
            raise ValidationError(f"BSON source file not found for approved collection {root!r}")
        collection_keys = {root}
        for key, source_root in roots.items():
            if source_root == root:
                while key != root:
                    collection_keys.add(key)
                    key = tables[key]["parent_table"]
        collection_tables = {key: tables[key] for key in collection_keys}
        collection_schema = {"collection_name": root, "tables": collection_tables}
        if progress:
            progress(f"Source collection: {root}")
        try:
            for doc in read_bson_file(by_name[root]):
                projected = _source_projection(doc, collection_schema, tables)
                for key, rows in projected.items():
                    if key in comparisons:
                        for row in rows:
                            comparisons[key].observe(row, source=True)
        except Exception as exc:
            raise ValidationError(f"Could not validate source {by_name[root]}: {exc}") from exc

    for comparison in comparisons.values():
        if progress:
            progress(f"Target table: {comparison.target}")
        names = ", ".join(quote_identifier(column.target) for column in comparison.columns)
        try:
            cursor.execute(f"SELECT {names} FROM {quote_identifier(comparison.target)}")
            while True:
                rows = cursor.fetchmany(1000)
                if not rows:
                    break
                for row in rows:
                    comparison.observe(row, source=False)
        except Exception as exc:
            raise ValidationError(f"Could not validate target {comparison.target}: {exc}") from exc
    return ValidationSnapshot(comparisons)


def _heading(letter, title):
    print("\n" + "=" * 60)
    print(f"CHECK {letter}: {title}")
    print("=" * 60)


def check_null_missing(snapshot):
    _heading("D", "NULL / MISSING SEMANTICS")
    passed = True
    for table in snapshot.tables.values():
        expected, actual = table.expected, table.actual
        missing_profiles = expected.null_profiles - actual.null_profiles
        extra_profiles = actual.null_profiles - expected.null_profiles
        ok = not (missing_profiles or extra_profiles or expected.required_null or actual.required_null)
        passed &= ok
        print(f"[{'OK' if ok else 'FAILED'}] `{table.target}`: "
              f"source rows={expected.count}, target rows={actual.count}, "
              f"missing source fields={sum(expected.missing.values())}, "
              f"explicit source nulls={sum(expected.explicit_null.values())}")
        for side, profiles in (("expected", missing_profiles), ("unexpected", extra_profiles)):
            for (identity, mask), count in list(profiles.items())[:5]:
                names = [column.target for index, column in enumerate(table.columns) if mask & (1 << index)]
                print(f"  {side} null profile: identity={identity.decode('utf-8')}, "
                      f"NULL columns={names}, occurrences={count}")
        for label, stats in (("source", expected), ("target", actual)):
            for column, count in stats.required_null.items():
                print(f"  [NOT NULL VIOLATION] {label} `{column}`: {count} null/missing value(s)")
    print("[NULL / MISSING VALIDATION PASSED]" if passed else "[NULL / MISSING VALIDATION FAILED]")
    return passed


def check_child_cardinality(snapshot):
    _heading("F", "ARRAY / CHILD CARDINALITY")
    children = [table for table in snapshot.tables.values() if table.parent_fk]
    if not children:
        print("[SKIP] No active child tables in the approved schema.")
        return None
    passed = True
    for table in children:
        expected, actual = table.expected, table.actual
        parents = set(expected.parent_counts) | set(actual.parent_counts)
        mismatches = [parent for parent in sorted(parents)
                      if expected.parent_counts[parent] != actual.parent_counts[parent]]
        positions_match = expected.positions == actual.positions
        ok = not mismatches and positions_match
        passed &= ok
        print(f"[{'OK' if ok else 'FAILED'}] `{table.target}`: "
              f"expected children={expected.count}, actual children={actual.count}, "
              f"parent count mismatches={len(mismatches)}")
        for parent in mismatches[:5]:
            print(f"  parent={parent.decode('utf-8')}: "
                  f"expected={expected.parent_counts[parent]}, actual={actual.parent_counts[parent]}")
        if not positions_match:
            print("  [ARRAY INDEX MISMATCH] Missing, extra, or duplicate item_index values per parent.")
    print("[CHILD CARDINALITY VALIDATION PASSED]" if passed else "[CHILD CARDINALITY VALIDATION FAILED]")
    return passed


def table_checksum(stats):
    """SHA-256 of sorted row SHA-256 digests with their multiplicities.

    Unlike XOR/sums, duplicate rows cannot cancel each other out. SQL result
    ordering and database-generated child IDs do not affect the digest.
    """
    digest = hashlib.sha256(b"migration-validator/sha256-multiset/v1\0")
    for row_hash, count in sorted(stats.row_hashes.items()):
        digest.update(row_hash)
        digest.update(count.to_bytes(8, "big"))
    return digest.hexdigest()


def check_checksums(snapshot):
    _heading("I", "FULL-DATA SHA-256 CHECKSUMS")
    passed = True
    for table in snapshot.tables.values():
        expected, actual = table.expected, table.actual
        source_digest, target_digest = table_checksum(expected), table_checksum(actual)
        ok = expected.count == actual.count and source_digest == target_digest
        passed &= ok
        print(f"[{'OK' if ok else 'FAILED'}] `{table.target}`: "
              f"source rows={expected.count}, target rows={actual.count}")
        print(f"  source SHA-256: {source_digest}")
        print(f"  target SHA-256: {target_digest}")
        if not ok:
            missing = sum((expected.row_hashes - actual.row_hashes).values())
            extra = sum((actual.row_hashes - expected.row_hashes).values())
            print(f"  Unmatched row occurrences: source={missing}, target={extra}")
    print("[CHECKSUM VALIDATION PASSED]" if passed else "[CHECKSUM VALIDATION FAILED]")
    return passed
