#!/bin/sh
# Container entrypoint for the prototype app image.
#
# `web` (default command):
#   0. wait until PostgreSQL accepts connections (when DB_ENGINE=postgres or
#      POSTGRES_HOST is set; Compose also waits for db service_healthy)
#   1. manage.py migrate --noinput      (creates/updates the schema; Postgres
#                                        in Compose, SQLite for a plain run)
#   2. manage.py seed_demo              (idempotent; only when DEMO=1)
#   3. manage.py runserver 0.0.0.0:8000 --noreload
#
# Any other command is executed as-is, e.g. the `mock` service runs:
#     python integration/mock_server.py
#
# Both services use the same image; no application logic lives in this script.
set -eu

cd /app

# Wait for PostgreSQL when it is configured. `depends_on: db: service_healthy`
# already covers a normal `docker compose up`; this loop keeps `restart` /
# `docker compose restart web` robust if the database is briefly restarting.
if [ "${DB_ENGINE:-}" = "postgres" ] || [ "${DB_ENGINE:-}" = "postgresql" ] || [ -n "${POSTGRES_HOST:-}" ]; then
    python - <<'PY'
import os
import sys
import time

import psycopg

host = os.environ.get("POSTGRES_HOST", "db")
port = int(os.environ.get("POSTGRES_PORT", "5432"))
user = os.environ.get("POSTGRES_USER", "ap_system")
password = os.environ.get("POSTGRES_PASSWORD", "ap_system_demo")
dbname = os.environ.get("POSTGRES_DB", "ap_system")
deadline = time.time() + 60
last_error = None
while time.time() < deadline:
    try:
        with psycopg.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            dbname=dbname,
            connect_timeout=3,
        ):
            print(f"[entrypoint] PostgreSQL is ready at {host}:{port}", flush=True)
            sys.exit(0)
    except Exception as exc:  # not ready yet; retry until the deadline
        last_error = exc
        time.sleep(1)
print(f"[entrypoint] PostgreSQL not ready after 60s: {last_error}", file=sys.stderr)
sys.exit(1)
PY
fi

if [ "${1:-web}" = "web" ]; then
    # Named volumes are mounted here; make sure the directories exist even for
    # a plain `docker run` without volumes.
    mkdir -p /data/media /data/journal 2>/dev/null || true

    python manage.py migrate --noinput

    if [ "${DEMO:-}" = "1" ]; then
        # Idempotent: safe on every restart; creates groups, demo users,
        # admin (unless DEMO_ADMIN=0) and the indexed source src_112.
        python manage.py seed_demo
    else
        echo "[entrypoint] DEMO=1 is not set; skipping seed_demo"
    fi

    exec python manage.py runserver 0.0.0.0:8000 --noreload
fi

exec "$@"
