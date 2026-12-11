#!/bin/sh
# Stop the self-contained cluster started by scripts/pg_start.sh (best effort).
set -eu
cd "$(dirname "$0")/.."
BASE=${PG_BASE:-$PWD/.pgdata}
PG_BIN=${PG_BIN:-/usr/lib/postgresql/16/bin}
PG_LIB=${PG_LIB:-}
export LD_LIBRARY_PATH="$PG_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
"$PG_BIN/pg_ctl" -D "$BASE/data" -m immediate -w -t 20 stop >/dev/null 2>&1 || true
