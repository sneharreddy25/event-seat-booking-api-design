#!/usr/bin/env bash
# One command: start Postgres + Redis (Debian/Ubuntu container), run every test layer.
set -euo pipefail
cd "$(dirname "$0")/.."
pip install -q -r requirements.txt
service postgresql start >/dev/null
su postgres -c "psql -tc \"ALTER USER postgres PASSWORD 'postgres'\"" >/dev/null
su postgres -c "psql -tc \"SELECT 1 FROM pg_database WHERE datname='seats'\" | grep -q 1 || createdb seats"
redis-cli ping >/dev/null 2>&1 || redis-server --daemonize yes >/dev/null
echo "== Layer 1-4: functional, concurrency, chaos, real-time (pytest) =="
python -m pytest -q
echo "== Layer 5: multi-process HTTP matrix (REPEAT=${REPEAT:-1}) =="
python -m loadtest.run_matrix
