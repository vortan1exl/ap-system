#!/bin/sh
# Container entrypoint for the prototype image.
#
# `web` (default command):
#   1. manage.py migrate --noinput      (creates/updates the SQLite schema)
#   2. manage.py seed_demo              (idempotent; only when DEMO=1)
#   3. manage.py runserver 0.0.0.0:8000 --noreload
#
# Any other command is executed as-is, e.g. the `mock` service runs:
#     python integration/mock_server.py
#
# Both services use the same image; no application logic lives in this script.
set -eu

cd /app

if [ "${1:-web}" = "web" ]; then
    # Named volumes are mounted here; make sure the directories exist even for
    # a plain `docker run` without volumes.
    mkdir -p /data/db /data/media /data/journal 2>/dev/null || true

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
