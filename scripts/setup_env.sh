#!/bin/bash
# scripts/setup_env.sh: build the uv-managed environment (.venv) from uv.lock.
set -euo pipefail

cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
    echo "Error: uv not found. Install it from https://docs.astral.sh/uv/getting-started/installation/" >&2
    exit 1
fi

echo "Syncing .venv from uv.lock (all extras)..."
uv sync --all-extras
uv run pre-commit install
echo "Done. Activate with: source .venv/bin/activate (or prefix commands with 'uv run')"
