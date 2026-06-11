"""
shared/ingest.py — Resilient multi-bot SQLite ingestion layer.

Designed to read heterogeneous bot databases (Nyx paper-tracker, Freqtrade,
arbitrary trade logs) without assuming a fixed schema. It introspects each
table, maps columns to a normalized trade/position model via fuzzy aliasing,
and degrades gracefully when fields are missing.

No external deps beyond stdlib. Safe for read-only concurrent access to
live bot databases (opens in immutable/WAL-friendly mode).
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable, Optional


# --- Column aliasing -------------------------------------------------------
# Maps a normalized field -> set of lowercased column names that may carry it.
# Order inside each set is irrelevant; first match in the table wins.
_ALIASES: dict[str, set[str]] = {
    "trade_id":   {"id", "trade_id", "tradeid", "pk", "rowid"},
    "symbol":     {"symbol", "pair", "ticker", "market", "mint", "token"},
    "side":       {"side", "direction", "is_short", "type"},
    "entry_px":   {"entry_px", "entry_price", "open_rate", "open_price", "buy_price"},
    "exit_px":    {"exit_px", "exit_price", "close_rate", "close_price", "sell_price"},
    "qty":        {"qty", "amount", "size", "quantity", "stake_amount",
                   "size_lamports"},
    "pnl":        {"pnl", "profit_abs", "profit", "realized_pnl", "net_pnl",
                   "pnl_usd", "pnl_lamports", "simulated_pnl"},
    "pnl_pct":    {"pnl_pct", "profit_ratio", "profit_pct", "roi"},
    "opened_at":  {"opened_at", "open_date", "open_time", "entry_time",
                   "created_at"},
    "closed_at":  {"closed_at", "close_date", "close_time", "exit_time"},
    "status":     {"status", "state", "is_open", "open"},
    "regime":     {"regime", "regime_state", "market_regime", "gate"},
    "stop_px":    {"stop_px", "stop_loss", "stoploss", "sl_price"},
    "tp_px":      {"tp_px", "take_profit", "tp_price", "target"},
}


@dataclass
class Trade:
    source: str
    trade_id: str
    symbol: str = ""
    side: str = "long"
    entry_px: Optional[float] = None
    exit_px: Optional[float] = None
    qty: Optional[float] = None
    pnl: Optional[float] = None
    pnl_pct: Optional[float] = None
    opened_at: Optional[str] = None
    closed_at: Optional[str] = None
    status: str = "unknown"
    regime: Optional[str] = None
    stop_px: Optional[float] = None
    tp_px: Optional[float] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_open(self) -> bool:
        s = str(self.status).lower()
        if s in {"open", "1", "true", "active", "live"}:
            return True
        if s in {"closed", "0", "false", "done", "exited"}:
            return False
        return self.closed_at is None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("raw", None)
        d["is_open"] = self.is_open
        return d


@dataclass
class BotSnapshot:
    source: str
    db_path: str
    ok: bool
    error: Optional[str] = None
    trades: list[Trade] = field(default_factory=list)
    scanned_at: float = field(default_factory=time.time)
    pnl_unit: str = "native"   # "lamports" | "usd" | "native"
    pnl_column: Optional[str] = None  # the actual column pnl was read from

    LAMPORTS_PER_SOL = 1_000_000_000

    @property
    def pnl_in_sol(self) -> bool:
        return self.pnl_unit == "lamports"

    def _to_display(self, lamports_value: float) -> float:
        """Convert a raw pnl number to its display unit (SOL if lamports)."""
        if self.pnl_unit == "lamports":
            return lamports_value / self.LAMPORTS_PER_SOL
        return lamports_value

    @property
    def open_trades(self) -> list[Trade]:
        return [t for t in self.trades if t.is_open]

    @property
    def closed_trades(self) -> list[Trade]:
        return [t for t in self.trades if not t.is_open]

    @property
    def realized_pnl(self) -> float:
        return sum(t.pnl or 0.0 for t in self.closed_trades)

    @property
    def realized_pnl_display(self) -> float:
        """Realized PnL in its human unit (SOL when source is lamports)."""
        return self._to_display(self.realized_pnl)

    @property
    def win_rate(self) -> Optional[float]:
        closed = [t for t in self.closed_trades if t.pnl is not None]
        if not closed:
            return None
        wins = sum(1 for t in closed if (t.pnl or 0) > 0)
        return wins / len(closed)

    @property
    def unit_label(self) -> str:
        return "SOL" if self.pnl_unit == "lamports" else (
            "USD" if self.pnl_unit == "usd" else "")

    def summary(self) -> dict[str, Any]:
        disp = self.realized_pnl_display
        return {
            "source": self.source,
            "ok": self.ok,
            "error": self.error,
            "open_count": len(self.open_trades),
            "closed_count": len(self.closed_trades),
            "realized_pnl": round(self.realized_pnl, 4),
            "realized_pnl_display": round(disp, 6),
            "unit": self.unit_label,
            "pnl_unit": self.pnl_unit,
            "win_rate": (round(self.win_rate, 4)
                         if self.win_rate is not None else None),
            "scanned_at": self.scanned_at,
        }


def _connect_ro(db_path: str) -> sqlite3.Connection:
    """Open read-only so we never lock a live bot's writer."""
    uri = f"file:{Path(db_path).resolve()}?mode=ro&immutable=0"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn: sqlite3.Connection) -> list[str]:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'"
    )
    return [r[0] for r in cur.fetchall()]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    cur = conn.execute(f'PRAGMA table_info("{table}")')
    return [r[1] for r in cur.fetchall()]


def _build_colmap(columns: list[str]) -> dict[str, str]:
    """Resolve normalized field -> actual column name for one table."""
    lower = {c.lower(): c for c in columns}
    colmap: dict[str, str] = {}
    for norm, aliases in _ALIASES.items():
        for a in aliases:
            if a in lower:
                colmap[norm] = lower[a]
                break
    return colmap


def _score_table(colmap: dict[str, str]) -> int:
    """Higher score = more trade-like. We pick the best table per DB."""
    weighted = {
        "symbol": 3, "entry_px": 3, "pnl": 3, "side": 2,
        "exit_px": 2, "opened_at": 1, "status": 1, "qty": 1,
    }
    score = sum(w for k, w in weighted.items() if k in colmap)
    # Strongly prefer full position tables that track open AND close plus an
    # explicit open flag — these carry the real lifecycle (e.g. Nyx's
    # paper_positions) over flat event logs that happen to share columns.
    if {"opened_at", "closed_at"} <= colmap.keys():
        score += 4
    if "stop_px" in colmap and "tp_px" in colmap:
        score += 2
    return score


def _coerce_float(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _row_to_trade(source: str, row: sqlite3.Row,
                  colmap: dict[str, str], idx: int) -> Trade:
    g = lambda key, default=None: (
        row[colmap[key]] if key in colmap and colmap[key] in row.keys()
        else default
    )
    tid = g("trade_id")
    return Trade(
        source=source,
        trade_id=str(tid) if tid is not None else f"{source}:{idx}",
        symbol=str(g("symbol", "")).strip(),
        side=_normalize_side(g("side")),
        entry_px=_coerce_float(g("entry_px")),
        exit_px=_coerce_float(g("exit_px")),
        qty=_coerce_float(g("qty")),
        pnl=_coerce_float(g("pnl")),
        pnl_pct=_coerce_float(g("pnl_pct")),
        opened_at=_str_or_none(g("opened_at")),
        closed_at=_str_or_none(g("closed_at")),
        status=str(g("status", "unknown")),
        regime=_str_or_none(g("regime")),
        stop_px=_coerce_float(g("stop_px")),
        tp_px=_coerce_float(g("tp_px")),
        raw=dict(row),
    )


def _normalize_side(v: Any) -> str:
    if v is None:
        return "long"
    s = str(v).strip().lower()
    # Numeric direction conventions vary: some bots use 1=long/-1=short
    # (Nyx), freqtrade uses is_short where 1=short. We treat -1 and the
    # explicit short/sell words as short; everything else defaults long.
    if s in {"-1", "short", "sell", "true"}:
        return "short"
    return "long"


def _str_or_none(v: Any) -> Optional[str]:
    return str(v) if v not in (None, "") else None


def ingest_db(db_path: str, source: Optional[str] = None,
              limit: int = 5000) -> BotSnapshot:
    """
    Read one bot SQLite DB, auto-detect the best trade table, and return a
    normalized snapshot. Never raises — failures are captured in .error.
    """
    src = source or Path(db_path).stem
    if not Path(db_path).exists():
        return BotSnapshot(src, db_path, ok=False, error="file not found")

    try:
        conn = _connect_ro(db_path)
    except sqlite3.Error as e:
        return BotSnapshot(src, db_path, ok=False, error=f"connect: {e}")

    try:
        best: tuple[int, str, dict[str, str]] | None = None
        for table in _tables(conn):
            cm = _build_colmap(_columns(conn, table))
            score = _score_table(cm)
            if score >= 4 and (best is None or score > best[0]):
                best = (score, table, cm)

        if best is None:
            return BotSnapshot(src, db_path, ok=False,
                               error="no trade-like table found")

        _, table, colmap = best
        cur = conn.execute(f'SELECT * FROM "{table}" LIMIT {int(limit)}')
        trades = [
            _row_to_trade(src, row, colmap, i)
            for i, row in enumerate(cur.fetchall())
        ]
        # Infer the unit of the PnL column so the UI can label it correctly.
        pnl_col = colmap.get("pnl")
        unit = "native"
        if pnl_col:
            low = pnl_col.lower()
            if "lamport" in low or "lamps" in low:
                unit = "lamports"
            elif "usd" in low or low in {"profit_abs", "pnl"}:
                unit = "usd"
        return BotSnapshot(src, db_path, ok=True, trades=trades,
                           pnl_unit=unit, pnl_column=pnl_col)
    except sqlite3.Error as e:
        return BotSnapshot(src, db_path, ok=False, error=f"query: {e}")
    finally:
        conn.close()


def ingest_many(paths: Iterable[tuple[str, str]]) -> list[BotSnapshot]:
    """paths: iterable of (source_name, db_path)."""
    return [ingest_db(p, source=name) for name, p in paths]
