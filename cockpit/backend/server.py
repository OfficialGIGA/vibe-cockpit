"""
cockpit/backend/server.py — Unified bot telemetry server.

FastAPI + WebSocket. Polls every configured bot DB on an interval, diffs the
state, and pushes deltas to connected browser clients. Serves a single-page
dashboard from cockpit/frontend/.

Config via cockpit.toml (or env COCKPIT_CONFIG). Each [[bot]] entry:
    name = "nyx"
    db   = "/Users/jason/Projects/nyx/paper_trades.db"

Run:
    uvicorn cockpit.backend.server:app --reload --port 8787
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import tomllib
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

# Make shared/ importable when run from repo root.
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from shared.ingest import ingest_db, BotSnapshot  # noqa: E402
from shared import panels  # noqa: E402


# --- Config ----------------------------------------------------------------
DEFAULT_CONFIG = ROOT / "cockpit" / "cockpit.toml"
POLL_SECONDS = float(os.environ.get("COCKPIT_POLL", "3.0"))


def load_bots() -> list[dict[str, str]]:
    cfg_path = Path(os.environ.get("COCKPIT_CONFIG", DEFAULT_CONFIG))
    if not cfg_path.exists():
        # No local config yet — fall back to the committed example so the
        # dashboard still boots and shows the user what to do.
        example = cfg_path.with_name("cockpit.example.toml")
        if example.exists():
            print(f"[cockpit] no {cfg_path.name} found — using "
                  f"{example.name}. Copy it and set your real DB paths:\n"
                  f"  cp {example} {cfg_path}", flush=True)
            cfg_path = example
        else:
            return []
    with open(cfg_path, "rb") as f:
        data = tomllib.load(f)
    bots = data.get("bot", [])
    return [{"name": b["name"], "db": b["db"]} for b in bots if "db" in b]


# --- Connection manager ----------------------------------------------------
class Hub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def join(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)

    async def leave(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        msg = json.dumps(payload, default=str)
        dead: list[WebSocket] = []
        async with self._lock:
            targets = list(self._clients)
        for ws in targets:
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            await self.leave(ws)


hub = Hub()
app = FastAPI(title="vibe-cockpit")

# Mutable runtime state shared across requests.
STATE: dict[str, Any] = {"bots": load_bots(), "last": {}, "history": {}}


def _snapshot_payload(snaps: list[BotSnapshot]) -> dict[str, Any]:
    bots = []
    portfolio_pnl = 0.0
    for s in snaps:
        summ = s.summary()
        portfolio_pnl += summ["realized_pnl"] or 0.0
        bots.append({
            **summ,
            "db_path": s.db_path,
            "open_trades": [t.to_dict() for t in s.open_trades][:50],
            "recent_closed": [
                t.to_dict() for t in
                sorted(s.closed_trades,
                       key=lambda t: t.closed_at or "", reverse=True)
            ][:25],
        })
    return {
        "type": "snapshot",
        "ts": time.time(),
        "portfolio_pnl": round(portfolio_pnl, 4),
        "bots": bots,
    }


async def poll_loop() -> None:
    """Background task: poll all DBs, push to clients on change."""
    while True:
        snaps = [ingest_db(b["db"], source=b["name"]) for b in STATE["bots"]]
        payload = _snapshot_payload(snaps)

        # Track a lightweight equity history per bot for sparklines.
        for b in payload["bots"]:
            hist = STATE["history"].setdefault(b["source"], [])
            hist.append({"ts": payload["ts"], "pnl": b["realized_pnl"]})
            del hist[:-200]  # cap memory

        signature = json.dumps(
            [(b["source"], b["open_count"], b["closed_count"],
              b["realized_pnl"]) for b in payload["bots"]],
            sort_keys=True,
        )
        if signature != STATE["last"].get("sig"):
            STATE["last"] = {"sig": signature, "payload": payload}
            await hub.broadcast(payload)

        await asyncio.sleep(POLL_SECONDS)


@app.on_event("startup")
async def _startup() -> None:
    asyncio.create_task(poll_loop())


@app.get("/api/state")
async def api_state() -> JSONResponse:
    snaps = [ingest_db(b["db"], source=b["name"]) for b in STATE["bots"]]
    return JSONResponse(_snapshot_payload(snaps))


@app.get("/api/history")
async def api_history() -> JSONResponse:
    return JSONResponse(STATE["history"])


def _bot_db(name: str) -> Optional[str]:
    for b in STATE["bots"]:
        if b["name"] == name:
            return b["db"]
    return None


@app.get("/api/bot/{name}/panels")
async def api_bot_panels(name: str) -> JSONResponse:
    """All analysis panels for one bot in a single round-trip."""
    db = _bot_db(name)
    if not db:
        return JSONResponse({"ok": False, "error": "unknown bot"}, status_code=404)
    return JSONResponse({
        "ok": True,
        "bot": name,
        "signals": panels.signals(db),
        "latency": panels.latency(db),
        "equity": panels.equity_curve(db),
        "regime": panels.regime_breakdown(db),
        "symbols": panels.symbol_breakdown(db),
    })


@app.get("/api/bot/{name}/catalog")
async def api_bot_catalog(name: str) -> JSONResponse:
    """Every table + row count — the 'show everything' raw explorer."""
    db = _bot_db(name)
    if not db:
        return JSONResponse({"ok": False, "error": "unknown bot"}, status_code=404)
    return JSONResponse(panels.table_catalog(db))


@app.get("/api/bot/{name}/table/{table}")
async def api_bot_table(name: str, table: str, limit: int = 200) -> JSONResponse:
    db = _bot_db(name)
    if not db:
        return JSONResponse({"ok": False, "error": "unknown bot"}, status_code=404)
    return JSONResponse(panels.raw_table(db, table, limit=limit))


@app.websocket("/ws")
async def ws(ws: WebSocket) -> None:
    await hub.join(ws)
    try:
        if STATE["last"].get("payload"):
            await ws.send_text(json.dumps(STATE["last"]["payload"], default=str))
        while True:
            await ws.receive_text()  # keepalive / client pings
    except WebSocketDisconnect:
        await hub.leave(ws)


# Serve the SPA. Mounted last so /api and /ws take precedence.
FRONTEND = ROOT / "cockpit" / "frontend"
if FRONTEND.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="ui")


@app.get("/healthz")
async def healthz() -> HTMLResponse:
    return HTMLResponse("ok")
