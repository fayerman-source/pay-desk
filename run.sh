#!/usr/bin/env bash
cd "$(dirname "$0")"
unset GEMINI_API_KEY  # ~/.bashrc exports an old free-tier key; the app reads its own .env
# One worker: the ledger lock must cover every payment (idempotency and daily cap).
exec uvicorn app:app --workers 1 --host 0.0.0.0 --port "${PORT:-8020}"
