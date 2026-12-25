#!/usr/bin/env bash
# Restore a backup written by deploy/backup.sh. Run from the repository root of a checkout that can build the
# stack (README, install steps 1-2):
#     bash deploy/restore.sh BACKUP_DIR [--no-worker] [--force] [--start | --no-start]
# All services are stopped before data is replaced. Once the restored counts match the backup, it asks whether to
# start all services; --start and --no-start answer in advance, and without a terminal they are started.
# The compose project is the usual one unless COMPOSE_PROJECT_NAME says otherwise, so a rehearsal can restore
# beside a live installation without touching it:
#     COMPOSE_PROJECT_NAME=skrestore API_PORT=8101 WEB_PORT=8181 bash deploy/restore.sh BACKUP_DIR --no-worker
# A project that already holds documents is refused unless --force, which replaces its data. Without a .env the
# backup's is used; a .env with different APP_SECRET_KEY or TOKEN_HASH_SECRET is refused, since every session
# and API token would stop working. --no-worker leaves the queue unprocessed, which a rehearsal wants: queued
# jobs would otherwise run and spend LLM credits.
#     bash deploy/restore.sh --counts      prints the counts backup.sh records, for the running project
set -euo pipefail
cd "$(dirname "$0")/.."

# The user and database come from the postgres container's own environment (POSTGRES_USER/POSTGRES_DB).
sql() { docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "$1"' sh "$1"; }
# The postgres image is always here; pulling another one would fail on an offline machine.
helper() { docker inspect -f '{{.Config.Image}}' "$(docker compose ps -aq postgres | head -1)"; }
counts() {
  local neo4j
  neo4j=$(docker compose exec -T neo4j sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#neo4j/}" --format plain "MATCH (n) RETURN count(n)"' | tail -1)
  printf '{"documents": %s, "chunks": %s, "lightrag_processed": %s, "neo4j_nodes": %s, "files": %s}\n' \
    "$(sql "select count(*) from documents where deleted_at is null")" \
    "$(sql "select count(*) from document_chunks")" \
    "$(sql "select count(*) from lightrag_doc_status where status = 'processed'")" \
    "$neo4j" \
    "$(docker run --rm --volumes-from "$(docker compose ps -aq api | head -1)":ro "$(helper)" sh -c 'find /data/files -type f | wc -l' | tr -d ' ')"
}
if [ "${1:-}" = --counts ]; then counts; exit 0; fi

BACKUP="" NO_WORKER=0 FORCE=0 START=ask
for arg in "$@"; do
  case "$arg" in --no-worker) NO_WORKER=1 ;; --force) FORCE=1 ;; --start) START=yes ;; --no-start) START=no ;; -*) echo "unknown option $arg" >&2; exit 2 ;; *) BACKUP=$arg ;; esac
done
[ -n "$BACKUP" ] && [ -f "$BACKUP/manifest.json" ] || { echo "usage: bash deploy/restore.sh BACKUP_DIR [--no-worker] [--force] [--start | --no-start]" >&2; exit 2; }
log() { printf '[%s] %s: %s\n' "$(date +%T)" "${PROJECT:-restore}" "$*" || true; }
quiet() { local output; output=$("$@" 2>&1) || { printf '%s\n' "$output" | tail -20; return 1; }; }
# shellcheck source=deploy/service-control.sh
. deploy/service-control.sh

log "verify $BACKUP"
python3 - "$BACKUP" <<'EOF'
import hashlib, json, pathlib, sys
backup = pathlib.Path(sys.argv[1])
for name, entry in json.loads((backup / "manifest.json").read_text())["files"].items():
    digest = hashlib.sha256()
    with open(backup / name, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    if digest.hexdigest() != entry["sha256"]:
        sys.exit(f"{name} does not match its checksum in manifest.json")
EOF
if [ ! -f .env ]; then
  cp "$BACKUP/env" .env && chmod 600 .env && log "using the backup's .env"
else
  for name in APP_SECRET_KEY TOKEN_HASH_SECRET; do
    [ "$(env_value $name .env)" = "$(env_value $name "$BACKUP/env")" ] \
      || { log ".env has a different $name from the backup; sessions and API tokens would stop working"; exit 1; }
  done
fi
# docker compose reads .env, so on a new machine the project is known only once .env came from the backup.
PROJECT=$(docker compose config --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["name"])')

log "postgres"
quiet docker compose up -d postgres
for _ in $(seq 60); do docker compose exec -T postgres sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1 && break; sleep 2; done
existing=$(sql "select count(*) from information_schema.tables where table_name = 'documents'")
if [ "$existing" != 0 ] && [ "$(sql "select count(*) from documents")" != 0 ] && [ "$FORCE" = 0 ]; then
  log "this project already holds documents; pass --force to replace them"; exit 1
fi
log "build"  # before anything is replaced: a failed build or pull leaves the installation as it was
quiet docker compose build
quiet docker compose pull --ignore-buildable --policy missing

log "stop all services; postgres comes back alone to be restored"
docker compose stop -t 120 >/dev/null 2>&1
trap 'log "RESTORE FAILED: the data is incomplete, so services were not started. Fix the cause and run again with --force"' EXIT
quiet docker compose up -d --wait postgres
log "postgres data"
sql "set client_min_messages = warning; drop schema public cascade; create schema public;" >/dev/null
docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error' < "$BACKUP/postgres.dump"

log "neo4j and files"
quiet docker compose create neo4j api
volume_of() {
  docker inspect -f "{{range .Mounts}}{{if eq .Destination \"$2\"}}{{.Name}}{{end}}{{end}}" "$(docker compose ps -aq "$1" | head -1)"
}
for pair in "neo4j /data neo4j.tgz" "api /data/files files.tgz"; do
  set -- $pair
  volume=$(volume_of "$1" "$2")
  [ -n "$volume" ] || { log "no volume on $1:$2"; exit 1; }
  docker run --rm -v "$volume":/data -v "$(cd "$BACKUP" && pwd)":/backup:ro "$(helper)" \
    sh -c "find /data -mindepth 1 -delete && tar xzf /backup/$3 --numeric-owner -C /data"
done

quiet docker compose up -d neo4j
wait_for_databases
log "compare with the backup"
counts | python3 -c '
import json, sys
expected = json.load(open(sys.argv[1]))["counts"]
actual = json.loads(sys.stdin.read())
for name, value in expected.items():
    mark = "ok  " if actual.get(name) == value else "FAIL"
    print(f"  {mark}  {name}: backup {value}, restored {actual.get(name)}")
sys.exit(0 if actual == expected else 1)' "$BACKUP/manifest.json"
trap - EXIT
log "restored"
if want_start "$START"; then
  log "start all services"
  if [ "$NO_WORKER" = 1 ]; then quiet docker compose up -d --scale worker=0
  else quiet docker compose up -d; fi
  wait_until_ready
else
  docker compose stop >/dev/null 2>&1
  log "all services are stopped; start them with: $(start_command up -d $([ "$NO_WORKER" = 0 ] || echo "--scale worker=0"))"
fi
