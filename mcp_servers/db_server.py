import csv
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("database-server")

DB_PATH = os.getenv("DB_PATH", "./data/sample_ecommerce.sqlite")
WORKSPACE_DIR = os.getenv("WORKSPACE_DIR", "./workspace")
MAX_RETURN_ROWS = 50

_FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|PRAGMA)\b",
    re.IGNORECASE,
)


def _connect_readonly(db_path: str) -> sqlite3.Connection:
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _load_column_descriptions(db_path: str, table_name: str) -> list[dict]:
    """Load BIRD database_description/{table}.csv if present alongside the SQLite file."""
    desc_dir = Path(db_path).resolve().parent / "database_description"
    if not desc_dir.exists():
        return []

    target_csv = None
    lower_name = f"{table_name.lower()}.csv"
    for p in desc_dir.iterdir():
        if p.is_file() and p.name.lower() == lower_name:
            target_csv = p
            break
    if not target_csv:
        return []

    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            with target_csv.open("r", encoding=enc, newline="") as f:
                reader = csv.DictReader(f)
                descs = []
                for row in reader:
                    col = (row.get("original_column_name") or "").strip()
                    cdesc = (row.get("column_description") or "").strip()
                    vdesc = (row.get("value_description") or "").strip()
                    if not col or (not cdesc and not vdesc):
                        continue
                    entry = {"column": col}
                    if cdesc:
                        entry["description"] = cdesc[:160]
                    if vdesc:
                        entry["values"] = vdesc[:160]
                    descs.append(entry)
                return descs
        except Exception:
            continue
    return []


@mcp.tool()
def list_tables() -> str:
    """List all available table names in the connected SQLite database."""
    try:
        with _connect_readonly(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
            ).fetchall()
            tables = [r["name"] for r in rows]
            return json.dumps({"tables": tables, "count": len(tables)}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


@mcp.tool()
def get_table_schema(table_names: list[str]) -> str:
    """Return CREATE TABLE DDL, column descriptions (if available), and up to 3 sample rows."""
    results = {}
    try:
        with _connect_readonly(DB_PATH) as conn:
            for tbl in table_names:
                meta = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?;",
                    (tbl,),
                ).fetchone()
                if not meta:
                    results[tbl] = {"error": f"Table '{tbl}' does not exist."}
                    continue
                samples = conn.execute(f'SELECT * FROM "{tbl}" LIMIT 3;').fetchall()
                col_descs = _load_column_descriptions(DB_PATH, tbl)
                tbl_info = {
                    "ddl": meta["sql"],
                    "sample_rows": [dict(r) for r in samples],
                }
                if col_descs:
                    tbl_info["column_descriptions"] = col_descs
                results[tbl] = tbl_info
        return json.dumps(results, ensure_ascii=False, default=str)
    except Exception as exc:
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


@mcp.tool()
def execute_sql(sql: str, save_csv_name: str = "") -> str:
    """Execute a read-only SELECT SQL query. Optionally save full results to a CSV in /workspace."""
    cleaned = sql.strip().rstrip(";")
    if not cleaned:
        return json.dumps({"error": "Empty SQL query."}, ensure_ascii=False)
    if _FORBIDDEN_SQL.search(cleaned):
        return json.dumps(
            {"error": "Security violation: Only read-only SELECT/WITH queries are allowed."},
            ensure_ascii=False,
        )
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
        return json.dumps(
            {"error": "Query must start with SELECT or WITH."},
            ensure_ascii=False,
        )

    try:
        with _connect_readonly(DB_PATH) as conn:
            deadline = time.monotonic() + 15.0
            conn.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0, 10000
            )
            try:
                cursor = conn.execute(cleaned)
                columns = [desc[0] for desc in cursor.description] if cursor.description else []
                all_rows = [dict(r) for r in cursor.fetchall()]
            finally:
                conn.set_progress_handler(None, 0)

        saved_path = None
        if save_csv_name and all_rows:
            safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", Path(save_csv_name).name)
            if not safe_name.endswith(".csv"):
                safe_name += ".csv"
            os.makedirs(WORKSPACE_DIR, exist_ok=True)
            out_file = Path(WORKSPACE_DIR) / safe_name
            with open(out_file, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=columns)
                writer.writeheader()
                writer.writerows(all_rows)
            saved_path = safe_name

        truncated = len(all_rows) > MAX_RETURN_ROWS
        payload = {
            "columns": columns,
            "total_rows": len(all_rows),
            "truncated": truncated,
            "rows": all_rows[:MAX_RETURN_ROWS],
        }
        if saved_path:
            payload["saved_csv"] = saved_path
        return json.dumps(payload, ensure_ascii=False, default=str)
    except Exception as exc:
        return json.dumps({"error": f"SQL Execution Error: {exc}"}, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="stdio")