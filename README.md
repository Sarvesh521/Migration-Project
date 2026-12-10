# MongoDB to MySQL Migration

This project migrates MongoDB dump data into MySQL using Docker or a local Python virtual environment.

## Start From Scratch

Run these commands to remove the existing project containers, drop the MySQL volume, and clear generated ETL outputs:

```bash
docker compose down -v --remove-orphans
```

```powershell
if (docker ps -aq -f name=^/admissions-mysql$) { docker rm -f admissions-mysql | Out-Null }
Remove-Item -Recurse -Force .etl_work, output\csv, output\rejects -ErrorAction SilentlyContinue
```

If you only want to remove this project’s container and data, the commands above are enough. They do not touch unrelated Docker containers.

## Run The Migration

1. Start MySQL:
```bash
docker compose up -d mysql
```

2. Run the generic MongoDB-to-MySQL ETL with the schema review port exposed:
```bash
docker compose run --rm -p 5000:5000 etl
```

Open `http://localhost:5000`, review the schema, and click **Approve & Execute Migration**. Wait for the migration to finish. This saves `output_generic/approved_schema.json`, which the validator needs.

3. Open a MySQL shell:
```bash
docker exec -it admissions-mysql mysql -u admissions -padmissions admissions
```

4. Inspect the tables inside MySQL:
```sql
SHOW TABLES;
SELECT COUNT(*) FROM users;
SELECT COUNT(*) FROM applications;
SELECT COUNT(*) FROM message;
```

## What The Script Does

- Reads the MongoDB dump files in this repository.
- Infers tables, columns, and relationships from the BSON documents.
- Opens the Web Schema Studio for review and saves the approved schema.
- Transforms MongoDB documents into parent and child table rows.
- Creates the approved MySQL tables and loads the data.

## Notes

- `output_generic/` contains the generated schema files. Keep the approved schema for validation of the corresponding migration.
- The ETL container runs `run_generic_etl.py` and reads the MongoDB dump files from the repository through a bind mount.
- For child tables included in the current approved schema, repeating an
  import replaces child rows for the source parents in each batch.
  Empty, missing, or null arrays in individual documents remove those parents'
  previous child rows. The replacement commits with the batch, and an insertion
  failure rolls it back. Generated child IDs can change during replacement.
- Tables absent from the current approved schema are left untouched. If a field
  disappears from the entire dump, inference may omit its former child table;
  that former table is outside the replacement and validation scope.
- Child replacement requires exact parent IDs and stops if another table has
  a foreign key referencing the child table, including on a first load.
  Source child fields that collide
  with generated IDs, parent references, or array indexes are rejected.
- Failed worker processes stop the migration with an error, so a partial load
  cannot produce the successful-migration summary.

## Validate a Generic Migration (WSL / Linux)

`verification_demo.py` requires the schema saved by `run_generic_etl.py` and
the corresponding migrated MySQL data. `output_generic/` is generated and
excluded from Git, so a fresh checkout does not include `approved_schema.json`.

From the project directory, with your virtual environment active:

```bash
python3 -m pip install -r requirements.txt
docker compose up -d mysql
python3 run_generic_etl.py --dump-dir rasp_db --db-uri mysql+pymysql://admissions:admissions@127.0.0.1:3307/admissions
```

Open `http://localhost:5000`, review the schema, and click **Approve & Execute
Migration**. After the migration finishes, run:

```bash
python3 verification_demo.py
```

For automatic schema approval, add `--headless` to the generic ETL command.
If you already ran the migration with a custom `--schema-output-dir`, use its
approved schema instead of running the migration again:

```bash
APPROVED_SCHEMA_PATH=/path/to/schema-output/approved_schema.json python3 verification_demo.py
```

The validator's default schema and BSON paths are relative to the project
directory. Set `APPROVED_SCHEMA_PATH` and `BSON_DIR` to use another migration's
schema and source dump. Explicit relative paths are resolved from your current
working directory. MySQL defaults to `127.0.0.1:3307` and the `admissions`
database; use `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER`, `MYSQL_PASSWORD`, and
`MYSQL_DB` to match another target.

### Full-data checks D, F, and I

The validator runs these checks across every source document and every active
target row, including child tables. It reads the database with `SELECT` queries.
Run it after the migration has finished.

| Check | What is compared |
| --- | --- |
| D — Null/missing semantics | Each row's expected null state for every active column, including fields absent from BSON, explicit nulls, and required columns. Empty strings, whitespace, zero, `False`, and JSON `null` remain distinct from SQL `NULL`. |
| F — Array/child cardinality | Expected child rows from arrays and nested objects versus actual counts per parent, plus array index multiplicities. Empty/missing/null containers, extra children, orphan parent IDs, and duplicate indexes are covered. |
| I — Checksums | SHA-256 row digests combined into a deterministic table digest with duplicate counts preserved. Both parent and child values are covered. |

The loader binds both missing fields and explicit BSON nulls as SQL `NULL`;
D reports their source counts separately and verifies that mapping. For child
tables, D identifies rows by the parent reference and array index where present.
Object children use a multiset of null profiles per parent.

Checksums normalize equivalent numeric, datetime, and JSON representations.
JSON object key order and SQL row order do not affect the result; JSON array
order, text whitespace, numeric value changes, datetime precision loss, and
duplicate row counts do. Generated child `id` values and excluded tables/columns
are omitted. Renamed tables, columns, parent references, and array indexes use
the approved schema mappings.

D/F/I share one source scan and one target scan. Missing inputs, missing target
tables/columns, unsupported checksum types, and failed scans are reported as
errors. A D/F/I mismatch or an incomplete scan gives a nonzero process exit code.
An approved schema with no active child tables explicitly skips F.

Run the regression tests in the virtual environment:

```bash
python3 -m unittest discover -s tests -v
```

To also test real MySQL conversions and deliberate corruption in
connection-local temporary tables, using the same `MYSQL_*` settings:

```bash
VALIDATOR_MYSQL_TEST=1 python3 -m unittest discover -s tests -v
```
