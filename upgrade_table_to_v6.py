import argparse
import importlib.util
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.py"


def load_config(path):
    spec = importlib.util.spec_from_file_location("crate_config", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def split_table_name(value):
    parts = value.split(".")
    if len(parts) == 1:
        return "doc", parts[0]
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1]
    raise SystemExit("ERROR: table name must be table or schema.table")


def quote_ident(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def qname(schema, table):
    return f"{quote_ident(schema)}.{quote_ident(table)}"


def major_version(version):
    if version is None:
        return None
    match = re.match(r"^(\d+)", str(version))
    return int(match.group(1)) if match else None


class CrateClient:
    def __init__(self, host, username, password):
        if not host:
            raise SystemExit("ERROR: DB_HOST is missing in config.py")

        base_url = host if re.match(r"^https?://", host) else f"http://{host}"
        parsed = urlparse(base_url)
        if not parsed.scheme or not parsed.netloc:
            raise SystemExit(f"ERROR: DB_HOST is not a valid host or URL: {host!r}")

        self.sql_url = base_url.rstrip("/") + "/_sql"
        self.username = username
        self.password = password

    def sql(self, stmt, args=None, expect_rows=True):
        payload = {"stmt": stmt}
        if args is not None:
            payload["args"] = args

        cmd = [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "-H",
            "Content-Type: application/json",
        ]
        if self.username or self.password:
            cmd.extend(["-u", f"{self.username}:{self.password}"])
        cmd.extend(["-d", json.dumps(payload), self.sql_url])

        proc = subprocess.run(cmd, text=True, capture_output=True)
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr)
            raise SystemExit(f"ERROR: SQL request failed for statement:\n{stmt}")

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"ERROR: CrateDB returned invalid JSON: {exc}\n{proc.stdout}")

        if "error" in data:
            message = data["error"].get("message", data["error"])
            raise SystemExit(f"ERROR: CrateDB SQL error: {message}\nStatement:\n{stmt}")

        if expect_rows:
            return data.get("rows", [])
        return data


def get_table_version(client, schema, table):
    rows = client.sql(
        """
        SELECT version['created']
        FROM information_schema.tables
        WHERE table_schema = ? AND table_name = ?
        """,
        [schema, table],
    )
    if not rows:
        raise SystemExit(f"ERROR: table not found: {schema}.{table}")
    return rows[0][0]


def get_show_create(client, table_ident, schema, table):
    rows = client.sql(f"SHOW CREATE TABLE {table_ident}")
    if not rows:
        raise SystemExit(f"ERROR: SHOW CREATE TABLE returned no DDL for {schema}.{table}")

    for value in rows[0]:
        if isinstance(value, str) and re.match(r"(?is)^\s*CREATE\s+TABLE\s+", value):
            return value

    raise SystemExit(
        f"ERROR: SHOW CREATE TABLE returned an unexpected result for {schema}.{table}: {rows[0]!r}"
    )


def create_tmp_ddl(original_ddl, tmp_ident):
    ddl = re.sub(
        r"(?is)^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[^\(]+?\(",
        f"CREATE TABLE {tmp_ident} (",
        original_ddl,
        count=1,
    )
    if ddl == original_ddl:
        raise SystemExit("ERROR: could not rewrite SHOW CREATE TABLE output for temporary table")
    return ddl


def get_insert_columns(client, schema, table):
    rows = client.sql(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = ?
          AND table_name = ?
          AND generation_expression IS NULL
          AND column_name NOT LIKE '%[%'
          AND column_name NOT LIKE '%]%'
        ORDER BY ordinal_position
        """,
        [schema, table],
    )
    if not rows:
        raise SystemExit(f"ERROR: no insertable columns found for {schema}.{table}")
    return [row[0] for row in rows]


def build_upgrade_statements(client, schema, table):
    original_ident = qname(schema, table)
    tmp_table = f"__upgrade_v6_{table}_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    tmp_ident = qname(schema, tmp_table)

    original_ddl = get_show_create(client, original_ident, schema, table)
    tmp_ddl = create_tmp_ddl(original_ddl, tmp_ident)

    columns = get_insert_columns(client, schema, table)
    column_list = ", ".join(quote_ident(column) for column in columns)

    return tmp_ident, [
        ("Create temporary table", tmp_ddl),
        (
            "Copy data",
            f"INSERT INTO {tmp_ident} ({column_list}) (SELECT {column_list} FROM {original_ident})",
        ),
        ("Swap temporary table into place", f"ALTER CLUSTER SWAP TABLE {tmp_ident} TO {original_ident}"),
        ("Drop old table left behind after swap", f"DROP TABLE {tmp_ident}"),
    ]


def parse_args():
    parser = argparse.ArgumentParser(
        description="Print a CrateDB table version and recreate/swap it if it was created before version 6."
    )
    parser.add_argument("table", help="Table name as table or schema.table. Unqualified tables use schema doc.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the SQL that would run, but do not alter the table.",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    if not CONFIG_PATH.exists():
        raise SystemExit(f"ERROR: config.py not found at {CONFIG_PATH}")

    config = load_config(CONFIG_PATH)
    client = CrateClient(
        getattr(config, "DB_HOST", "localhost:4200"),
        getattr(config, "DB_USERNAME", "root"),
        getattr(config, "DB_PASSWORD", ""),
    )

    schema, table = split_table_name(args.table)
    before = get_table_version(client, schema, table)

    print(f"Table: {schema}.{table}")
    print(f"Version before: {before}")

    major = major_version(before)
    if major is None:
        raise SystemExit(f"ERROR: could not parse table version: {before!r}")

    if major >= 6:
        print("No upgrade needed: table version is already 6 or newer.")
        after = get_table_version(client, schema, table)
        print(f"Version after: {after}")
        return

    print(f"Upgrade needed: table was created by CrateDB major version {major}.")
    tmp_ident, statements = build_upgrade_statements(client, schema, table)

    if args.dry_run:
        print("Dry run: no SQL changes will be executed.")
        for label, stmt in statements:
            print(f"\n-- {label}\n{stmt};")
        after = get_table_version(client, schema, table)
        print(f"\nVersion after: {after}")
        return

    created_tmp = False
    swapped = False
    try:
        for label, stmt in statements:
            print(f"{label}...")
            client.sql(stmt, expect_rows=False)
            if label == "Create temporary table":
                created_tmp = True
            if label == "Swap temporary table into place":
                swapped = True
    finally:
        if created_tmp and not swapped:
            try:
                client.sql(f"DROP TABLE IF EXISTS {tmp_ident}", expect_rows=False)
            except SystemExit:
                print(f"WARNING: failed to clean up temporary table {tmp_ident}", file=sys.stderr)

    after = get_table_version(client, schema, table)
    print(f"Version after: {after}")


if __name__ == "__main__":
    main()
