"""
shared/panels.py — Auxiliary panel queries for the interactive deck.

Beyond the core trade snapshot, bots expose richer telemetry: signal streams,
latency logs, equity snapshots, regime history. This module pulls those when
present and degrades to empty results when a table is missing — so a panel
shows "no data" instead of crashing the dashboard.

Every function is table-existence-guarded and read-only. Nothing here assumes
a schema; it probes for known table/column shapes and adapts.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Optional


def _connect(db_path: str) -> Optional[sqlite3.Connection]:
    if not Path(db_path).exists():
        return None
    try:
        uri = f"file:{Path(db_path).resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    )
    return cur.fetchone() is not None


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.Error:
        return set()


def _first_table(conn: sqlite3.Connection, candidates: list[str]) -> Optional[str]:
    for t in candidates:
        if _has_table(conn, t):
            return t
    return None


def _rows(conn: sqlite3.Connection, sql: str,
          params: tuple = ()) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []


# --- Panels ----------------------------------------------------------------
def signals(db_path: str, limit: int = 50) -> dict[str, Any]:
    """Recent trading signals (edge, confidence, regime, score)."""
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "rows": [], "error": "db unreachable"}
    try:
        tbl = _first_table(conn, ["signals", "signal", "alerts"])
        if not tbl:
            return {"ok": True, "rows": [], "note": "no signals table"}
        cols = _cols(conn, tbl)
        order = "timestamp" if "timestamp" in cols else (
            "id" if "id" in cols else "rowid")
        rows = _rows(conn,
                     f'SELECT * FROM "{tbl}" ORDER BY {order} DESC LIMIT ?',
                     (limit,))
        return {"ok": True, "table": tbl, "rows": rows}
    finally:
        conn.close()


def latency(db_path: str, limit: int = 100) -> dict[str, Any]:
    """Execution latency log (rpc_ms, exec_ms, total_ms)."""
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "rows": [], "error": "db unreachable"}
    try:
        tbl = _first_table(conn, ["latency_log", "latency", "exec_log"])
        if not tbl:
            return {"ok": True, "rows": [], "note": "no latency table"}
        rows = _rows(conn,
                     f'SELECT * FROM "{tbl}" ORDER BY timestamp DESC LIMIT ?',
                     (limit,))
        # Aggregate quick stats for the panel header.
        stats = {}
        for key in ("rpc_ms", "exec_ms", "total_ms", "total_ms"):
            vals = [r[key] for r in rows if r.get(key) is not None]
            if vals:
                stats[key] = {
                    "avg": round(sum(vals) / len(vals), 2),
                    "max": round(max(vals), 2),
                    "min": round(min(vals), 2),
                }
        return {"ok": True, "table": tbl, "rows": rows[:limit], "stats": stats}
    finally:
        conn.close()


def equity_curve(db_path: str, limit: int = 500) -> dict[str, Any]:
    """
    Cumulative equity over time. Prefers a dedicated snapshots table; falls
    back to integrating closed-trade PnL chronologically.
    """
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "points": [], "error": "db unreachable"}
    try:
        # Path A: explicit balance/pnl snapshots.
        snap = _first_table(conn, ["snapshots", "equity", "balance_log"])
        if snap:
            cols = _cols(conn, snap)
            yfield = "balance" if "balance" in cols else (
                "pnl" if "pnl" in cols else None)
            if yfield:
                rows = _rows(
                    conn,
                    f'SELECT timestamp, {yfield} AS y FROM "{snap}" '
                    f'ORDER BY timestamp ASC LIMIT ?', (limit,))
                pts = [{"t": r["timestamp"], "y": r["y"]}
                       for r in rows if r.get("y") is not None]
                if pts:
                    return {"ok": True, "source": snap, "field": yfield,
                            "points": pts}

        # Path B: integrate closed-position pnl over time.
        pos = _first_table(conn, ["paper_positions", "trades", "paper_trades"])
        if pos:
            cols = _cols(conn, pos)
            pnlf = next((c for c in
                         ("pnl_lamports", "pnl_usd", "pnl", "simulated_pnl")
                         if c in cols), None)
            tf = next((c for c in ("closed_at", "timestamp", "opened_at")
                       if c in cols), None)
            if pnlf and tf:
                rows = _rows(
                    conn,
                    f'SELECT {tf} AS t, {pnlf} AS p FROM "{pos}" '
                    f'WHERE {pnlf} IS NOT NULL AND {tf} IS NOT NULL '
                    f'ORDER BY {tf} ASC LIMIT ?', (limit,))
                cum, pts = 0.0, []
                for r in rows:
                    try:
                        cum += float(r["p"])
                    except (TypeError, ValueError):
                        continue
                    pts.append({"t": r["t"], "y": round(cum, 4)})
                if pts:
                    return {"ok": True, "source": f"{pos} (integrated)",
                            "field": pnlf, "points": pts}
        return {"ok": True, "points": [], "note": "no equity data"}
    finally:
        conn.close()


def regime_breakdown(db_path: str) -> dict[str, Any]:
    """PnL and trade count grouped by market regime."""
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "rows": [], "error": "db unreachable"}
    try:
        pos = _first_table(conn, ["paper_positions", "trades", "paper_trades"])
        if not pos:
            return {"ok": True, "rows": [], "note": "no position table"}
        cols = _cols(conn, pos)
        if "regime" not in cols:
            return {"ok": True, "rows": [], "note": "no regime column"}
        pnlf = next((c for c in
                     ("pnl_lamports", "pnl_usd", "pnl", "simulated_pnl")
                     if c in cols), None)
        if not pnlf:
            return {"ok": True, "rows": [], "note": "no pnl column"}
        rows = _rows(
            conn,
            f'SELECT regime, COUNT(*) AS n, '
            f'SUM(CASE WHEN {pnlf} > 0 THEN 1 ELSE 0 END) AS wins, '
            f'SUM({pnlf}) AS total_pnl, AVG({pnlf}) AS avg_pnl '
            f'FROM "{pos}" WHERE regime IS NOT NULL GROUP BY regime '
            f'ORDER BY total_pnl DESC')
        for r in rows:
            r["win_rate"] = (round(r["wins"] / r["n"], 4)
                             if r["n"] else None)
        return {"ok": True, "table": pos, "pnl_col": pnlf, "rows": rows}
    finally:
        conn.close()


def symbol_breakdown(db_path: str, limit: int = 25) -> dict[str, Any]:
    """Top symbols by absolute PnL contribution."""
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "rows": [], "error": "db unreachable"}
    try:
        pos = _first_table(conn, ["paper_positions", "trades", "paper_trades"])
        if not pos:
            return {"ok": True, "rows": [], "note": "no position table"}
        cols = _cols(conn, pos)
        if "symbol" not in cols:
            return {"ok": True, "rows": [], "note": "no symbol column"}
        pnlf = next((c for c in
                     ("pnl_lamports", "pnl_usd", "pnl", "simulated_pnl")
                     if c in cols), None)
        if not pnlf:
            return {"ok": True, "rows": [], "note": "no pnl column"}
        rows = _rows(
            conn,
            f'SELECT symbol, COUNT(*) AS n, '
            f'SUM(CASE WHEN {pnlf} > 0 THEN 1 ELSE 0 END) AS wins, '
            f'SUM({pnlf}) AS total_pnl FROM "{pos}" '
            f'WHERE symbol IS NOT NULL GROUP BY symbol '
            f'ORDER BY ABS(SUM({pnlf})) DESC LIMIT ?', (limit,))
        for r in rows:
            r["win_rate"] = (round(r["wins"] / r["n"], 4)
                             if r["n"] else None)
        return {"ok": True, "rows": rows}
    finally:
        conn.close()


def table_catalog(db_path: str) -> dict[str, Any]:
    """List every table + row count — powers the 'show everything' raw view."""
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "tables": [], "error": "db unreachable"}
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = []
        for n in names:
            try:
                cnt = conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]
            except sqlite3.Error:
                cnt = None
            out.append({"name": n, "rows": cnt,
                        "columns": sorted(_cols(conn, n))})
        return {"ok": True, "tables": out}
    finally:
        conn.close()


def raw_table(db_path: str, table: str, limit: int = 200) -> dict[str, Any]:
    """Fetch raw rows from any table (read-only, name-validated)."""
    conn = _connect(db_path)
    if conn is None:
        return {"ok": False, "rows": [], "error": "db unreachable"}
    try:
        if not _has_table(conn, table):
            return {"ok": False, "rows": [], "error": "no such table"}
        # table name validated against sqlite_master above; safe to interpolate
        rows = _rows(conn, f'SELECT * FROM "{table}" LIMIT ?', (limit,))
        return {"ok": True, "table": table, "rows": rows,
                "columns": sorted(_cols(conn, table))}
    finally:
        conn.close()
