#!/usr/bin/env bash
# Back up everything an installation needs to be restored on another machine. Run from the repository root:
#     bash deploy/backup.sh [BACKUP_DIR] [--force] [--start | --no-start]
# Writes postgres.dump (pg_dump: documents, chunks, vectors, the queue, LightRAG's tables), neo4j.tgz and files.tgz
# (the volumes), env (the .env secrets, mode 600) and manifest.json
# (counts and checksums that deploy/restore.sh checks). All services are stopped first; postgres and neo4j
# stay up only while they are read. At the end, or when a step fails, it asks whether to start all services;
# --start and --no-start answer in advance, and without a terminal (cron) they are started. --force backs up while jobs are running (the workers hand their
# jobs back to the queue when stopped, and the copy holds them as queued) or when the disk may be too small.
set -euo pipefail
cd "$(dirname "$0")/.."

OUT="" FORCE=0 START=ask
for arg in "$@"; do
  case "$arg" in --force) FORCE=1 ;; --start) START=yes ;; --no-start) START=no ;; -*) echo "unknown option $arg" >&2; exit 2 ;; *) OUT=$arg ;; esac
done
OUT=${OUT:-$HOME/softnix-backups/$(date +%F-%H%M)-full}
# A refused run leaves only its log behind.
if [ -e "$OUT" ] && [ -n "$(ls -A "$OUT" | grep -vx backup.log)" ]; then echo "$OUT is not empty" >&2; exit 1; fi
mkdir -p "$OUT" && chmod 700 "$OUT"
OUT=$(cd "$OUT" && pwd)  # docker reads a relative path in -v as a volume name
log() { printf '[%s] %s\n' "$(date +%T)" "$*" | tee -a "$OUT/backup.log" || true; }
# shellcheck source=deploy/service-control.sh
. deploy/service-control.sh
# The user and database come from the postgres container's own environment (POSTGRES_USER/POSTGRES_DB).
sql() { docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "$1"' sh "$1"; }
volume_of() {  # the volume mounted at $2 in service $1's container, whatever the compose project is called
  docker inspect -f "{{range .Mounts}}{{if eq .Destination \"$2\"}}{{.Name}}{{end}}{{end}}" "$(docker compose ps -aq "$1" | head -1)"
}

log "preflight"
docker compose config -q
[ -f .env ] || { log ".env is missing"; exit 1; }
# Already running, unless an earlier run left everything stopped.
docker compose start postgres neo4j >/dev/null 2>&1 || { log "postgres and neo4j could not be started"; exit 1; }
wait_for_databases
running=$(sql "select count(*) from processing_jobs where status = 'running'")
if [ "$running" != 0 ] && [ "$FORCE" = 0 ]; then
  log "$running job(s) are running; wait for them or pass --force"; exit 1
fi

neo4j_volume=$(volume_of neo4j /data) files_volume=$(volume_of api /data/files)
[ -n "$neo4j_volume" ] && [ -n "$files_volume" ] || { log "could not find the neo4j and files volumes"; exit 1; }
# The postgres image is always here; pulling another one would fail on an offline machine.
helper=$(docker inspect -f '{{.Config.Image}}' "$(docker compose ps -aq postgres | head -1)")
volumes_kb=$(docker run --rm -v "$neo4j_volume":/neo4j:ro -v "$files_volume":/files:ro "$helper" \
  sh -c 'du -skc /neo4j /files 2>/dev/null || true' | tail -1 | cut -f1)
needed_mb=$(( volumes_kb / 1024 + $(sql "select pg_database_size(current_database()) / 1048576") ))
free_mb=$(df -Pm "$OUT" | tail -1 | awk '{print $4}')
log "up to $needed_mb MB needed before compression, $free_mb MB free"
if [ "$free_mb" -lt "$needed_mb" ] && [ "$FORCE" = 0 ]; then log "not enough space in $OUT; free some or pass --force"; exit 1; fi

start_or_leave() {
  if want_start "$START"; then
    log "start all services"
    docker compose start >/dev/null 2>&1 || { log "could not start them; run: $(start_command up -d)"; return 1; }
    wait_until_ready
  else
    docker compose stop >/dev/null 2>&1
    log "all services are stopped; start them with: $(start_command start)"
  fi
}
trap 'log "BACKUP FAILED: $OUT is incomplete"; start_or_leave' EXIT
log "stop all services; postgres and neo4j stay up until they are read"
docker compose stop web worker api lightrag redis >/dev/null 2>&1

log "counts"
bash deploy/restore.sh --counts > "$OUT/counts.json"
log "$(cat "$OUT/counts.json")"

log "postgres"
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$OUT/postgres.dump"
docker compose exec -T postgres pg_restore --list < "$OUT/postgres.dump" | grep -q "TABLE DATA public documents" \
  || { log "postgres.dump has no documents table"; exit 1; }

log "neo4j ($neo4j_volume) and files ($files_volume)"
docker compose stop -t 120 neo4j postgres >/dev/null 2>&1
docker run --rm -v "$neo4j_volume":/data:ro -v "$OUT":/backup "$helper" tar --numeric-owner -czf /backup/neo4j.tgz -C /data .
docker run --rm -v "$files_volume":/data:ro -v "$OUT":/backup "$helper" tar --numeric-owner -czf /backup/files.tgz -C /data .

log "verify"
for archive in neo4j files; do tar tzf "$OUT/$archive.tgz" >/dev/null || { log "$archive.tgz is unreadable"; exit 1; }; done

cp .env "$OUT/env" && chmod 600 "$OUT/env"
sizes=$(python3 - "$OUT" "$(git rev-parse HEAD)" <<'EOF'
import hashlib, json, pathlib, sys
out = pathlib.Path(sys.argv[1])
def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()
files = {name: {"sha256": sha256(out / name), "bytes": (out / name).stat().st_size}
         for name in ("postgres.dump", "neo4j.tgz", "files.tgz", "env")}
manifest = {"git_commit": sys.argv[2], "counts": json.loads((out / "counts.json").read_text()), "files": files}
(out / "manifest.json").write_text(json.dumps(manifest, indent=2))
print(json.dumps({name: f"{entry['bytes'] / 1e6:.0f} MB" for name, entry in files.items()}))
EOF
)
log "$sizes"
trap - EXIT
log "backup written to $OUT"
start_or_leave
