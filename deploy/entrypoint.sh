#!/usr/bin/env sh
set -eu

alembic -c /app/apps/server/alembic.ini upgrade head
exec uvicorn aoc_server.main:app --host "${AOC_HOST:-0.0.0.0}" --port "${AOC_PORT:-8080}" --proxy-headers
