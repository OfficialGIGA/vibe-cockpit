# vibe-cockpit

Three local tools for running and watching crypto trading bots, in one repo.
No cloud, no telemetry leaving your machine — just Python pointed at your own
SQLite databases and processes.

```
vibe-cockpit/
├── cockpit/     # live telemetry dashboard (FastAPI + WebSocket)
├── sentinel/    # process watchdog — auto-restart, leak detection
├── tldr/        # honest codebase summarizer / repo auditor
└── shared/      # schema-agnostic SQLite ingest layer
```

## cockpit — unified bot dashboard

Reads any number of bot databases and shows live PnL, open positions, win
rate, and per-bot equity sparklines in one browser tab. Pushes updates over
WebSocket the moment a trade opens or closes.

The ingest layer (`shared/ingest.py`) introspects each database and fuzzy-maps
columns, so it works against Nyx, Freqtrade, or any trade-logging schema
without per-bot adapters. Databases are opened read-only — it never locks a
live bot's writer.

```bash
pip install -r requirements.txt
# copy the example config and point it at your real databases
cp cockpit/cockpit.example.toml cockpit/cockpit.toml
# edit cockpit/cockpit.toml — set each bot's db path
uvicorn cockpit.backend.server:app --port 8787
# open http://localhost:8787
```

Your local `cockpit.toml` is gitignored, so your machine-specific database
paths never get committed.

## sentinel — process watchdog

Watches your bot processes by command-line regex. Restarts them on death with
exponential backoff, and SIGTERM→SIGKILLs any process that blows past its RSS
limit (silent overnight memory leaks are real). Emits structured JSONL events
that cockpit — or `tail -f` — can consume.

```bash
# edit sentinel/sentinel.toml
python sentinel/sentinel.py --config sentinel/sentinel.toml
```

Works with `psutil` for accurate CPU/RSS, and degrades to `ps` if it's absent.

## tldr — codebase auditor

Point it at any repo. It profiles languages, extracts the import graph, finds
entrypoints, flags oversized files, scans for leaked-looking secrets, and
catches naming-vs-content mismatches (a repo called `quantum-*` with nothing
quantum inside gets flagged). Built for auditing unknown codebases fast.

```bash
python tldr/tldr.py /path/to/some/repo
python tldr/tldr.py /path/to/repo --json > audit.json
```

Zero external dependencies — stdlib only.

## requirements

Python 3.12+. `fastapi` and `uvicorn` for the dashboard; `psutil` recommended
for sentinel; tldr needs nothing beyond the standard library.

## license

MIT
