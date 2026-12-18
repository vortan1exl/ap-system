# Runtime image for the prototype: one app image runs the Compose services
# `web` (Django + runserver, PostgreSQL via psycopg) and `mock` (the standalone
# mock university IS). PostgreSQL 14 (`db`) and Nginx (`nginx`) are separate
# official images in docker-compose.yml; no worker/queue is included.
#
# Base: python:3.13-slim (same Python minor as the tested host .venv 3.13).
# All pinned dependencies in requirements.txt ship as manylinux/pure wheels
# (including psycopg[binary]), so no compiler, build-essential or libpq is
# needed.

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Europe/Samara

WORKDIR /app

# Dependencies are installed at build time only; runtime is offline.
# psycopg[binary] (PostgreSQL driver) is pinned here; the host .venv keeps
# running on SQLite without it.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --requirement /app/requirements.txt

# Application code, templates, static files, report fonts (reports/fonts),
# demo source for seed_demo (docs/demo/sources/src_112.txt) and demo inputs.
# .dockerignore keeps .venv, .git, .tmp, db.sqlite3, media, mock_is, caches
# and tests out of the context.
COPY . /app/

# Normalise the entrypoint and make it executable. `sed` strips a possible
# CR from a Windows checkout; the image runs it via `/bin/sh` as well, so a
# CRLF working tree cannot break container startup.
RUN sed -i 's/\r$//' /app/docker-entrypoint.sh \
    && chmod +x /app/docker-entrypoint.sh \
    && mkdir -p /data/media /data/journal

EXPOSE 8000

ENTRYPOINT ["/bin/sh", "/app/docker-entrypoint.sh"]
# Default command: run the web service (wait for DB + migrate + idempotent
# seed + runserver). The `mock` Compose service overrides this with:
#     python integration/mock_server.py
CMD ["web"]
