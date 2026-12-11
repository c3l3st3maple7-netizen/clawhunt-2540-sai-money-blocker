#!/bin/sh
# Start a self-contained PostgreSQL 16 cluster on TCP 127.0.0.1 with SCRAM password auth.
# PG_BIN / PG_LIB may point at any PostgreSQL 16 installation; without them the binaries are
# taken from `pg_config --bindir` (or the usual Debian path). This is a convenience for offline
# runs; CI uses the postgres:16 service container instead.
set -eu
cd "$(dirname "$0")/.."
BASE=${PG_BASE:-$PWD/.pgdata}
if [ -z "${PG_BIN:-}" ]; then
  if command -v pg_config >/dev/null 2>&1; then
    PG_BIN=$(pg_config --bindir)
  else
    PG_BIN=/usr/lib/postgresql/16/bin
  fi
fi
if [ -z "${PG_LIB:-}" ] && [ -d "$PG_BIN/../lib" ]; then
  PG_LIB=$(cd "$PG_BIN/../lib" && pwd)
fi
PG_LIB=${PG_LIB:-}
PORT=${PG_PORT:-55711}
DB=${PG_DB:-qa_2540}
USER_=${PG_USER:-postgres}
PASS=${PG_PASSWORD:-pocpass}
if [ ! -x "$PG_BIN/initdb" ]; then
  echo "PostgreSQL 16 binaries not found under $PG_BIN (set PG_BIN)" >&2
  exit 1
fi
export LD_LIBRARY_PATH="$PG_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
mkdir -p "$BASE/sock"
if [ ! -s "$BASE/data/PG_VERSION" ]; then
  printf '%s' "$PASS" > "$BASE/pw"
  if ! "$PG_BIN/initdb" -D "$BASE/data" -U "$USER_" --auth-host=scram-sha-256 \
      --auth-local=trust --pwfile="$BASE/pw" -E UTF8 --locale=C >"$BASE/initdb.log" 2>&1; then
    rm -rf "$BASE/data"
    if [ -n "${PG_TEMPLATE:-}" ] && [ -d "$PG_TEMPLATE" ]; then
      cp -a "$PG_TEMPLATE" "$BASE/data"
    else
      echo "initdb failed — see $BASE/initdb.log" >&2
      exit 1
    fi
  fi
fi
cat > "$BASE/data/pg_hba.conf" <<HBA
# local superuser access for provisioning, TCP requires SCRAM (password) auth
local   all             all                                     trust
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256
HBA
rm -f "$BASE/data/postmaster.pid"
"$PG_BIN/pg_ctl" -D "$BASE/data" -o "-p $PORT -k $BASE/sock -c listen_addresses=127.0.0.1 \
  -c fsync=off -c max_connections=100 -c password_encryption=scram-sha-256" \
  -l "$BASE/server.log" -w -t 60 start >/dev/null
"${PYTHON:-python3}" - "$BASE/sock" "$PORT" "$USER_" "$PASS" "$DB" <<'PY'
import sys

import psycopg
from psycopg import sql

sock, port, user, password, db = sys.argv[1:6]
with psycopg.connect(host=sock, port=port, user=user, dbname="postgres", autocommit=True) as conn:
    conn.execute(sql.SQL("ALTER USER {} PASSWORD {}").format(sql.Identifier(user), sql.Literal(password)))
    row = conn.execute("select datctype from pg_database where datname = %s", (db,)).fetchone()
    if row is not None and row[0] != "C.UTF-8":
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db)))
        row = None
    if row is None:
        conn.execute(
            sql.SQL(
                "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' "
                "LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8'"
            ).format(sql.Identifier(db))
        )
with psycopg.connect(host="127.0.0.1", port=port, user=user, password=password, dbname=db) as conn:
    print("postgres:", conn.execute("select version()").fetchone()[0])
PY
