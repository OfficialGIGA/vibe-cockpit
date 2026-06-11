#!/usr/bin/env bash
# Launch cockpit from anywhere — resolves to the repo root regardless of cwd.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"
[ -d .venv ] || python -m venv .venv
source .venv/bin/activate
pip install -q -r requirements.txt
exec uvicorn cockpit.backend.server:app --port "${1:-8787}"
