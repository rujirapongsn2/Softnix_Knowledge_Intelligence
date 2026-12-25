# Shared by backup.sh and restore.sh, which source it from the repository root and define log.
# log must never fail: a full disk or a closed terminal would otherwise end the script before services are started.

trap '' HUP  # a dropped SSH connection must not end the run halfway with everything stopped

env_value() { grep -E "^$1=" "$2" | tail -1 | cut -d= -f2- || true; }

wait_for_databases() {  # up to 3 minutes, for containers that were only just started
  for _ in $(seq 60); do
    # shellcheck disable=SC2016
    if docker compose exec -T postgres sh -c 'pg_isready -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' </dev/null >/dev/null 2>&1 \
      && docker compose exec -T neo4j sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#neo4j/}" "RETURN 1"' </dev/null >/dev/null 2>&1
    then return 0; fi
    sleep 3
  done
  log "postgres or neo4j did not become ready"; return 1
}

# want_start ask|yes|no: whether to start all services now. Without a terminal nobody can answer, so a scheduled
# run starts them rather than leave the system down.
want_start() {
  local answer
  if [ "$1" != ask ]; then [ "$1" = yes ]; return; fi
  if [ ! -t 0 ]; then log "no terminal to ask on; starting all services"; return 0; fi
  while true; do
    read -r -p "Start all services now? [y/n] " answer || { log "the terminal is gone; starting all services"; return 0; }
    case "$answer" in [Yy]|[Yy][Ee][Ss]) return 0 ;; [Nn]|[Nn][Oo]) return 1 ;; esac
  done
}

# The command that starts what this run stopped. It repeats the settings given for this run only, because without
# them a rehearsal's command would act on the live installation.
start_command() {
  local name settings=""
  for name in COMPOSE_PROJECT_NAME COMPOSE_FILE API_PORT WEB_PORT; do
    if [ -n "${!name:-}" ]; then settings+="$name=$(printf %q "${!name}") "; fi
  done
  echo "${settings}docker compose $*"
}

wait_until_ready() {  # up to 7.5 minutes
  local port=${API_PORT:-$(env_value API_PORT .env)}
  local url="http://127.0.0.1:${port:-8001}/ready"
  local deadline=$((SECONDS + 450))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if curl -sf -m 30 "$url" >/dev/null; then log "all services are ready"; return 0; fi
    sleep 5
  done
  log "services were started but $url is not ready; see: docker compose ps"; curl -s -m 30 "$url" || true; return 1
}
