"""SQLite cache for dimensions and codelist data, namespaced per provider."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def _get_db_path() -> Path:
    from .base import get_cache_dir
    return get_cache_dir() / "cache.db"


_INITIALIZED_DBS: set[str] = set()


@contextmanager
def _db_conn() -> Iterator[sqlite3.Connection]:
    """Yield a ready-to-use connection, then commit and close it."""
    db_path = _get_db_path()
    db_key = str(db_path.resolve())
    db_existed = db_path.exists()
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    try:
        # Re-create the schema when this DB file is new to us OR the file did
        # not exist before connecting (e.g. a fresh provider cache, or the user
        # deleted cache.db during a long-lived process). Keyed on the resolved
        # absolute path so a relative path + CWD change can't alias two files.
        if not db_existed or db_key not in _INITIALIZED_DBS:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS structure_dims (
                    structure_id TEXT NOT NULL,
                    dimension_id TEXT NOT NULL,
                    position     INTEGER,
                    codelist_id  TEXT,
                    cached_at    REAL NOT NULL,
                    codelist_agency TEXT,
                    PRIMARY KEY (structure_id, dimension_id)
                );
                CREATE TABLE IF NOT EXISTS codelist_info (
                    codelist_id TEXT PRIMARY KEY,
                    description TEXT,
                    cached_at   REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS codelist_values (
                    codelist_id TEXT NOT NULL,
                    code_id     TEXT NOT NULL,
                    code_name   TEXT,
                    code_parent TEXT,
                    code_order  INTEGER,
                    cached_at   REAL NOT NULL,
                    PRIMARY KEY (codelist_id, code_id)
                );
                CREATE TABLE IF NOT EXISTS invalid_datasets (
                    df_id       TEXT PRIMARY KEY,
                    marked_at   REAL NOT NULL,
                    description TEXT
                );
                CREATE TABLE IF NOT EXISTS available_constraints (
                    df_id        TEXT NOT NULL,
                    dimension_id TEXT NOT NULL,
                    code_id      TEXT NOT NULL,
                    cached_at    REAL NOT NULL,
                    PRIMARY KEY (df_id, dimension_id, code_id)
                );
            """)
            # In-place migration: add columns missing from a pre-existing
            # codelist_values table (CREATE TABLE IF NOT EXISTS cannot evolve
            # an existing table). ADD COLUMN is O(1) and leaves old rows NULL.
            # Note: codelists cached before this upgrade keep NULL
            # code_parent/code_order until they are re-fetched (on TTL expiry);
            # until then get_codelist_hierarchy() returns null parent/order even
            # for hierarchical codelists. Delete cache.db to refresh immediately.
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(codelist_values)")
            }
            for col, decl in (("code_parent", "TEXT"), ("code_order", "INTEGER")):
                if col not in existing_cols:
                    conn.execute(
                        f"ALTER TABLE codelist_values ADD COLUMN {col} {decl}"
                    )
            # structure_dims gained codelist_agency: rows cached without it
            # resolve codelists agency-blind, so drop them and refetch the DSD.
            dims_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(structure_dims)")
            }
            if "codelist_agency" not in dims_cols:
                conn.execute("ALTER TABLE structure_dims ADD COLUMN codelist_agency TEXT")
                conn.execute("DELETE FROM structure_dims")
                # Commit now: the ALTER is already durable, and a later
                # rollback must not bring the agency-less rows back.
                conn.commit()
            _INITIALIZED_DBS.add(db_key)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


from .cache_config import CONSTRAINTS_CACHE_TTL, METADATA_CACHE_TTL


# --- structure dims ---

def get_cached_dims(structure_id: str) -> dict[str, Any] | None:
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM structure_dims WHERE structure_id = ? ORDER BY position",
            (structure_id,),
        ).fetchall()
    if not rows:
        return None
    if time.time() - rows[0]["cached_at"] > METADATA_CACHE_TTL:
        return None
    return {
        row["dimension_id"]: {
            "id": row["dimension_id"],
            "position": row["position"],
            "codelist_id": row["codelist_id"],
            "codelist_agency": row["codelist_agency"],
        }
        for row in rows
    }


def save_dims(structure_id: str, dims: dict[str, Any]) -> None:
    now = time.time()
    with _db_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO structure_dims "
            "(structure_id, dimension_id, position, codelist_id, cached_at, codelist_agency) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (structure_id, d["id"], d["position"], d["codelist_id"], now, d.get("codelist_agency"))
                for d in dims.values()
            ],
        )


# --- codelist info (description) ---

def is_codelist_info_cached(codelist_id: str) -> bool:
    with _db_conn() as conn:
        row = conn.execute(
            "SELECT cached_at FROM codelist_info WHERE codelist_id = ?",
            (codelist_id,),
        ).fetchone()
    if row is None:
        return False
    return bool(time.time() - row["cached_at"] <= METADATA_CACHE_TTL)


def get_cached_codelist_info(codelist_id: str) -> str | None:
    with _db_conn() as conn:
        row = conn.execute(
            "SELECT description FROM codelist_info WHERE codelist_id = ?",
            (codelist_id,),
        ).fetchone()
    return row["description"] if row else None


def save_codelist_info(codelist_id: str, description: str | None) -> None:
    with _db_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO codelist_info VALUES (?, ?, ?)",
            (codelist_id, description, time.time()),
        )


# --- codelist values ---

def get_cached_codelist_values(codelist_id: str) -> list[dict[str, Any]] | None:
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT code_id, code_name, code_parent, code_order, cached_at "
            "FROM codelist_values WHERE codelist_id = ? ORDER BY code_id",
            (codelist_id,),
        ).fetchall()
    if not rows:
        return None
    if time.time() - rows[0]["cached_at"] > METADATA_CACHE_TTL:
        return None
    return [
        {
            "id": r["code_id"],
            "name": r["code_name"],
            "parent": r["code_parent"],
            "order": r["code_order"],
        }
        for r in rows
    ]


def save_codelist_values(codelist_id: str, values: list[dict[str, Any]]) -> None:
    now = time.time()
    with _db_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO codelist_values "
            "(codelist_id, code_id, code_name, code_parent, code_order, cached_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (codelist_id, v["id"], v["name"], v.get("parent"), v.get("order"), now)
                for v in values
            ],
        )


# --- available constraints ---

def get_cached_available_constraints(df_id: str) -> dict[str, Any] | None:
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT dimension_id, code_id, cached_at FROM available_constraints WHERE df_id = ?",
            (df_id,),
        ).fetchall()
    if not rows:
        return None
    if time.time() - rows[0]["cached_at"] > CONSTRAINTS_CACHE_TTL:
        return None
    result: dict[str, Any] = {}
    for row in rows:
        result.setdefault(row["dimension_id"], []).append(row["code_id"])
    return result


def save_available_constraints(df_id: str, constraints: dict[str, Any]) -> None:
    now = time.time()
    rows = [
        (df_id, dim_id, code_id, now)
        for dim_id, codes in constraints.items()
        for code_id in codes
    ]
    with _db_conn() as conn:
        conn.execute("DELETE FROM available_constraints WHERE df_id = ?", (df_id,))
        conn.executemany(
            "INSERT OR REPLACE INTO available_constraints VALUES (?, ?, ?, ?)", rows
        )


# --- invalid datasets ---

def save_invalid_dataset(df_id: str, description: str | None = None) -> None:
    with _db_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO invalid_datasets VALUES (?, ?, ?)",
            (df_id, time.time(), description),
        )


def get_invalid_dataset_ids() -> set[str]:
    with _db_conn() as conn:
        rows = conn.execute("SELECT df_id FROM invalid_datasets").fetchall()
    return {row["df_id"] for row in rows}


def list_invalid_datasets() -> list[dict[str, Any]]:
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT df_id, description, marked_at FROM invalid_datasets ORDER BY marked_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def delete_invalid_dataset(df_id: str) -> bool:
    """Delete a dataset from the blacklist. Returns True if it existed."""
    with _db_conn() as conn:
        cur = conn.execute("DELETE FROM invalid_datasets WHERE df_id = ?", (df_id,))
        return bool(cur.rowcount > 0)


# The bulk_constraint_fetch / bulk_constraint_index tables lived here. They were
# written on every catalog rebuild and never read: the only reader was
# get_df_ids_with_content_constraint(), which had no callers. The signal they
# carried — whether a dataflow has a contentconstraint — travels in the
# has_constraint column of dataflows.parquet, which is what discovery reads.


# --- cache statistics (visibility, issue #26) ---

# TTL that governs each cached table; None means the rows never expire.
# `ts_col` is the timestamp column each table stores (invalid_datasets uses
# marked_at, not cached_at).
_TABLE_TTLS: dict[str, tuple[float | None, str]] = {
    "structure_dims": (METADATA_CACHE_TTL, "cached_at"),
    "codelist_info": (METADATA_CACHE_TTL, "cached_at"),
    "codelist_values": (METADATA_CACHE_TTL, "cached_at"),
    "available_constraints": (CONSTRAINTS_CACHE_TTL, "cached_at"),
    "invalid_datasets": (None, "marked_at"),
}


def cache_stats() -> dict[str, Any]:
    """Per-table cache statistics: sizes, freshness and age.

    `fresh` counts the rows a read would serve as a cache hit right now
    (within the table's TTL); `expired` the rows past it. `invalid_datasets`
    has no TTL and is always fresh. Ages are seconds since `cached_at`.
    """
    now = time.time()
    db_path = _get_db_path()
    tables: list[dict[str, Any]] = []
    with _db_conn() as conn:
        for table, (ttl, ts_col) in _TABLE_TTLS.items():
            rows = conn.execute(
                f"SELECT COUNT(*) AS n, MIN({ts_col}) AS oldest, MAX({ts_col}) AS newest "
                f"FROM {table}"
            ).fetchone()
            n = rows["n"] or 0
            if ttl is None or n == 0:
                fresh, expired = n, 0
            else:
                fresh = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE ? - {ts_col} <= ?",
                    (now, ttl),
                ).fetchone()["n"]
                expired = n - fresh
            tables.append(
                {
                    "table": table,
                    "rows": n,
                    "fresh": fresh,
                    "expired": expired,
                    "ttl_s": ttl,
                    "oldest_age_s": (now - rows["oldest"]) if rows["oldest"] else None,
                    "newest_age_s": (now - rows["newest"]) if rows["newest"] else None,
                }
            )
    return {
        "db_path": str(db_path),
        "db_size_bytes": db_path.stat().st_size if db_path.exists() else 0,
        "tables": tables,
    }
