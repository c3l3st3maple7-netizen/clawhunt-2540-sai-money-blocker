#!/bin/sh
# QA gate: ruff + mypy + pytest, on a real PostgreSQL 16 when one is available.
#   1. PIC_TEST_DSN already set  -> use it
#   2. PG_BIN points at PG16 bin -> start the self-contained cluster in .pgdata and use it
#   3. otherwise                 -> run anyway; the three review-queue tests skip (never fake-pass)
set -eu
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
if [ -z "${PIC_TEST_DSN:-}" ] && [ -n "${PG_BIN:-}" ] && [ -x "$PG_BIN/initdb" ]; then
  sh scripts/pg_start.sh
  trap 'sh scripts/pg_stop.sh >/dev/null 2>&1 || true' EXIT INT TERM
  export PIC_TEST_DSN="postgresql+psycopg://${PG_USER:-postgres}:${PG_PASSWORD:-pocpass}@127.0.0.1:${PG_PORT:-55711}/${PG_DB:-qa_2540}"
fi
"$PY" -m ruff check --force-exclude app tests scripts
"$PY" -m mypy app tests scripts
"$PY" -m pytest "$@"
