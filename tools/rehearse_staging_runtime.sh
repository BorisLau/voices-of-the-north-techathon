#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export LC_ALL=C
BIN="${PG16_BIN:-/opt/homebrew/opt/postgresql@16/bin}"
PY="${VTN_TEST_PYTHON:-python3}"
T="$(mktemp -d /tmp/vtn-staging-smoke.XXXXXX)"
cleanup() {
  if [[ -f "$T/data/postmaster.pid" ]]; then
    "$BIN/pg_ctl" -D "$T/data" -m fast -w stop || return
  fi
  "$PY" -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$T"
}
trap cleanup EXIT
"$BIN/initdb" -D "$T/data" --encoding=UTF8 -U drill_owner --auth-local=trust --auth-host=scram-sha-256 > "$T/init.log"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=localhost' -keyout "$T/data/server.key" -out "$T/data/server.crt" > "$T/tls.log" 2>&1
chmod 600 "$T/data/server.key"
PORT="$("$PY" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
"$BIN/pg_ctl" -D "$T/data" -l "$T/pg.log" -o "-c listen_addresses=127.0.0.1 -c ssl=on -k $T -p $PORT" -w start
owner() { env -i PATH=/usr/bin:/bin LC_ALL=C "$BIN/psql" -X -v ON_ERROR_STOP=1 -h "$T" -p "$PORT" -U drill_owner -d postgres "$@"; }
owner -Atc 'SHOW server_version'
owner -f supabase/migrations/202611130001_vtn_backend.sql
owner -f supabase/roles/vtn_runtime.sql
# Disposable credential confined to this local cluster and child processes.
pw="$(openssl rand -hex 24)"
printf "ALTER ROLE vtn_runtime PASSWORD '%s';\n" "$pw" | owner >/dev/null
dsn="postgresql://vtn_runtime:$pw@localhost:$PORT/postgres?hostaddr=127.0.0.1&sslmode=verify-full&sslrootcert=$T/data/server.crt"
run() {
  local mode="$1"; shift
  env -i PATH=/usr/bin:/bin LC_ALL=C VTN_ENV_FILE=/dev/null VTN_ENV=staging \
    DATABASE_URL="$dsn" VTN_DATABASE_REQUIRED=1 VTN_RECORDS_DIR="$T/audio" VTN_DB_PATH="$T/records.db" \
    VTN_OIDC_ENABLED=1 VTN_OIDC_CLIENT_ID=fixture-id VTN_OIDC_CLIENT_SECRET=unused-local-fixture \
    VTN_OIDC_REDIRECT_URI=https://staging.example.test/api/auth/oidc/callback \
    VTN_ALLOWED_ORIGINS=https://staging.example.test VTN_INVITE_EMAILS=member@example.test,other@example.test,reviewer@example.test \
    VTN_ADMIN_EMAILS=reviewer@example.test VTN_DEMO_AUTH=0 VTN_DEMO_ALLOW_ADMIN=0 \
    VTN_SECRET="$(openssl rand -hex 32)" "$@" "$PY" tools/test_staging_runtime.py "$mode"
}
run ready
run padded-unsafe 'VTN_POSTGRES_BOOTSTRAP= 1 '
run invalid 'VTN_POSTGRES_BOOTSTRAP=maybe'
owner -c 'REVOKE SELECT ON public.questions FROM vtn_runtime'
run revoked-select
env -i PATH=/usr/bin:/bin LC_ALL=C VTN_ENV_FILE=/dev/null VTN_ENV=local \
    VTN_POSTGRES_BOOTSTRAP=' ' "$PY" -c 'import storage; assert storage.POSTGRES_BOOTSTRAP; print("PASS blank local override preserves bootstrap default")'
