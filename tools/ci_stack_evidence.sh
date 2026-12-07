#!/usr/bin/env bash
# Persist only allowlisted container metadata and PostgreSQL error categories.
set -euo pipefail
out=$1 project=$2 env_file=$3
# An explicit empty list means the lane failed before its images were ready.
read -ra images <<< "${4-python:dev web:dev verify:latest}"
mkdir -p "$out"
stack=(docker compose --env-file "$env_file" -p "$project" -f compose.yaml)
{
  candidate=$(git rev-parse HEAD)
  base=${CI_BASE:-$(git rev-parse --verify HEAD^1 2>/dev/null || git rev-parse HEAD)}
  source=${CI_SOURCE_HEAD:-$candidate}
  event=${GITHUB_EVENT_NAME:-local}
  for image in "${images[@]}"; do
    if id=$(docker image inspect --format '{{.Id}}' "$project-$image" 2>/dev/null); then
      ref="eureka-ci/$source/$base/$candidate/${image%:*}:$event"
      docker image tag "$id" "$ref"
      printf 'image=%s id=%s\n' "$ref" "$id"
    fi
  done
  date -u +'%FT%TZ'
  printf 'project=%s run=%s attempt=%s source=%s base=%s candidate=%s\n' "$project" "${GITHUB_RUN_ID:-local}" "${GITHUB_RUN_ATTEMPT:-1}" "${CI_SOURCE_HEAD:-local}" "${CI_BASE:-local}" "$(git rev-parse HEAD)"
  docker version --format '{{.Server.Version}}'
  docker compose version
  getconf _NPROCESSORS_ONLN
  awk '/^Mem(Total|Available):/' /proc/meminfo
  "${stack[@]}" ps --all --format '{{.Service}} {{.State}} {{.Status}}'
  mapfile -t ids < <("${stack[@]}" ps --all --quiet)
  if (( ${#ids[@]} )); then
    docker inspect --format '{{.Name}} {{.Image}} {{.HostConfig.Memory}} {{.State.ExitCode}}' "${ids[@]}"
    docker inspect --format '{{.Name}} port_bindings={{len .HostConfig.PortBindings}} networks={{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "${ids[@]}"
    docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "${ids[@]}"
  fi
} > "$out/stack.txt"
pg=$("${stack[@]}" ps -q postgres)
if [[ -n $pg ]]; then
  docker logs --tail 150 "$pg" 2>&1 | awk '
    /out of shared memory/ {print "out_of_shared_memory"; next}
    /deadlock detected/ {print "deadlock_detected"; next}
    /lock timeout/ {print "lock_timeout"; next}
    match($0, /(ERROR|FATAL|PANIC|WARNING):/) {print substr($0,RSTART,RLENGTH)}
  ' > "$out/postgres-log-categories.txt"
  "${stack[@]}" exec -T postgres sh -ec 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$out/postgres.txt" <<'SQL'
SELECT name, setting FROM pg_settings WHERE name IN ('server_version','max_connections','max_locks_per_transaction','max_prepared_transactions');
SELECT 'locks',mode,granted,count(*) FROM pg_locks GROUP BY mode,granted;
SELECT 'connections',count(*) FROM pg_stat_activity;
SELECT to_regclass('public.alembic_version') IS NOT NULL AS migrated \gset
\if :migrated
SELECT 'migration',version_num FROM alembic_version;
\endif
SQL
fi
