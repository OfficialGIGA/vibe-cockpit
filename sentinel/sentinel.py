"""
sentinel/sentinel.py — Process & resource watchdog with auto-restart.

Watches configured processes (by command match or PID file), restarts them on
death with exponential backoff, and tracks CPU/RSS over time to catch leaks.
Emits structured JSONL events that vibe-cockpit (or anything) can tail.

Pure stdlib + psutil (optional — degrades to /proc & ps if missing).

Config: sentinel.toml
    [[watch]]
    name        = "nyx"
    match       = "python.*nyx"      # regex against full cmdline
    restart_cmd = "python /Users/jason/Projects/nyx/run.py"
    cwd         = "/Users/jason/Projects/nyx"
    rss_mb_max  = 1500               # alert/kill if exceeded
    grace_sec   = 5

Run:
    python sentinel/sentinel.py --config sentinel.toml
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:
    import psutil  # type: ignore
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False


# --- Event log -------------------------------------------------------------
class EventLog:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, **fields) -> None:
        rec = {"ts": time.time(), **fields}
        line = json.dumps(rec, default=str)
        with open(self.path, "a") as f:
            f.write(line + "\n")
        # Mirror to stderr for live tailing.
        print(line, file=sys.stderr, flush=True)


# --- Process discovery -----------------------------------------------------
def _iter_procs():
    """Yield (pid, cmdline_str, rss_bytes, cpu_pct) across psutil/proc/ps."""
    if _HAS_PSUTIL:
        for p in psutil.process_iter(["pid", "cmdline", "memory_info"]):
            try:
                cmd = " ".join(p.info["cmdline"] or [])
                rss = p.info["memory_info"].rss if p.info["memory_info"] else 0
                yield p.info["pid"], cmd, rss, p.cpu_percent(None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return
    # Fallback: ps (portable on macOS + Linux).
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid=,rss=,command="], text=True
        )
    except Exception:
        return
    for ln in out.splitlines():
        parts = ln.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid, rss_kb, cmd = parts
        try:
            yield int(pid), cmd, int(rss_kb) * 1024, 0.0
        except ValueError:
            continue


def find_pid(pattern: re.Pattern[str]) -> Optional[tuple[int, int]]:
    """Return (pid, rss_bytes) of first process whose cmdline matches."""
    self_pid = os.getpid()
    for pid, cmd, rss, _cpu in _iter_procs():
        if pid == self_pid:
            continue
        if pattern.search(cmd):
            return pid, rss
    return None


# --- Watch target ----------------------------------------------------------
@dataclass
class Watch:
    name: str
    match: re.Pattern[str]
    restart_cmd: Optional[str] = None
    cwd: Optional[str] = None
    rss_mb_max: Optional[float] = None
    grace_sec: float = 5.0
    # runtime
    backoff: float = field(default=1.0)
    last_pid: Optional[int] = None
    restarts: int = 0
    down_since: Optional[float] = None

    def restart(self, log: EventLog) -> None:
        if not self.restart_cmd:
            log.emit(level="warn", watch=self.name,
                     event="down_no_restart_cmd")
            return
        try:
            subprocess.Popen(
                self.restart_cmd, shell=True, cwd=self.cwd,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.restarts += 1
            log.emit(level="info", watch=self.name, event="restart",
                     attempt=self.restarts, backoff=round(self.backoff, 1))
        except Exception as e:
            log.emit(level="error", watch=self.name,
                     event="restart_failed", err=str(e))

    def kill_overgrown(self, pid: int, rss_mb: float, log: EventLog) -> None:
        log.emit(level="warn", watch=self.name, event="rss_exceeded",
                 pid=pid, rss_mb=round(rss_mb, 1), limit=self.rss_mb_max)
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(self.grace_sec)
            os.kill(pid, signal.SIGKILL)  # ensure dead
        except ProcessLookupError:
            pass
        except Exception as e:
            log.emit(level="error", watch=self.name,
                     event="kill_failed", err=str(e))


def load_watches(cfg_path: str) -> tuple[list[Watch], EventLog, float]:
    with open(cfg_path, "rb") as f:
        cfg = tomllib.load(f)
    log = EventLog(cfg.get("event_log", "sentinel_events.jsonl"))
    interval = float(cfg.get("interval_sec", 4.0))
    watches = []
    for w in cfg.get("watch", []):
        watches.append(Watch(
            name=w["name"],
            match=re.compile(w["match"]),
            restart_cmd=w.get("restart_cmd"),
            cwd=w.get("cwd"),
            rss_mb_max=w.get("rss_mb_max"),
            grace_sec=float(w.get("grace_sec", 5.0)),
        ))
    return watches, log, interval


def run(cfg_path: str) -> None:
    watches, log, interval = load_watches(cfg_path)
    log.emit(level="info", event="sentinel_start",
             watching=[w.name for w in watches], psutil=_HAS_PSUTIL)

    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))

    while not stop["flag"]:
        for w in watches:
            hit = find_pid(w.match)
            if hit is None:
                if w.down_since is None:
                    w.down_since = time.time()
                    log.emit(level="warn", watch=w.name, event="down")
                # Backoff-gated restart.
                if time.time() - w.down_since >= w.backoff:
                    w.restart(log)
                    w.backoff = min(w.backoff * 2, 60.0)
                    w.down_since = time.time()
                continue

            pid, rss = hit
            if w.last_pid != pid:
                log.emit(level="info", watch=w.name, event="alive", pid=pid)
                w.last_pid = pid
            w.down_since = None
            w.backoff = 1.0  # healthy → reset

            rss_mb = rss / (1024 * 1024)
            if w.rss_mb_max and rss_mb > w.rss_mb_max:
                w.kill_overgrown(pid, rss_mb, log)

        time.sleep(interval)

    log.emit(level="info", event="sentinel_stop")


def main() -> None:
    ap = argparse.ArgumentParser(description="process watchdog")
    ap.add_argument("--config", default="sentinel.toml")
    args = ap.parse_args()
    run(args.config)


if __name__ == "__main__":
    main()
