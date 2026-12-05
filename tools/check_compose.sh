#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
unset POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY MATERIAL_ACCESS_KEY MATERIAL_SECRET_KEY EVENT_WORKER_PASSWORD RECOVERY_PASSWORD COMPOSE_PROFILES
# Several services export the same runtime image. Serialize tag writes on containerd stores.
export COMPOSE_BAKE=false COMPOSE_PARALLEL_LIMIT=1
suffix=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
mkdir -p .local/verification
logs=${EUREKA_COMPOSE_LOG_DIR:-$(mktemp -d "$PWD/.local/verification/compose.XXXXXXXX")}
echo "Compose project suffix: $suffix; logs: $logs"
test_stack=(docker compose --env-file .env.test.example -f compose.yaml -p "eureka-s0-test-$suffix")
dev_stack=(docker compose --env-file .env.example -f compose.yaml -f compose.override.yaml -p "eureka-s0-dev-$suffix")

archive_services() {
  local phase=$1
  shift
  "$@" ps --all > "$logs/$phase.ps" &&
    "$@" logs --timestamps --no-color | python3 tools/compose_log.py services > "$logs/$phase.services"
}

archive_failed=0
verify_phase() {
  local phase=$1
  local -n stack=$2
  shift 2
  local name="eureka-verify-$suffix-$phase"
  echo "Verify phase: $phase"
  set +e
  "${stack[@]}" run -T --name "$name" "$@" 2>&1 |
    python3 -u tools/compose_log.py verify | tee "$logs/$phase.log"
  local codes=("${PIPESTATUS[@]}")
  set -e
  if (( codes[1] || codes[2] )); then archive_failed=1; return 1; fi
  printf '%s exit=%s\n' "$phase" "${codes[0]}" | tee -a "$logs/phases"
  if docker container inspect "$name" >/dev/null 2>&1; then docker rm "$name" >/dev/null; fi
  return "${codes[0]}"
}

cleanup() {
  local status=$? image tag
  trap - EXIT
  if (( archive_failed )) || ! archive_services test-final "${test_stack[@]}" ||
     ! archive_services dev-final "${dev_stack[@]}"; then
    echo "Archive incomplete; retained projects with suffix $suffix." >&2
    exit 1
  fi
  "${dev_stack[@]}" --profile verify down --volumes --timeout 10 || status=1
  "${test_stack[@]}" --profile verify down --volumes --timeout 10 || status=1
  for project in "eureka-s0-test-$suffix" "eureka-s0-dev-$suffix"; do
    for tag in python:dev web:dev verify:latest; do
      image="$project-$tag"
      if docker image inspect "$image" >/dev/null 2>&1; then docker image rm "$image" || status=1; fi
    done
  done
  exit "$status"
}
trap cleanup EXIT

echo "Validate the Compose files and ensure required configuration fails closed"
"${test_stack[@]}" config --quiet
"${dev_stack[@]}" config --quiet
if POSTGRES_PASSWORD= "${test_stack[@]}" config --quiet 2>/dev/null; then
  echo "Compose accepted an empty PostgreSQL password" >&2
  exit 1
fi
if S3_SECRET_KEY= "${test_stack[@]}" config --quiet 2>/dev/null; then
  echo "Compose accepted an empty object storage secret" >&2
  exit 1
fi

echo "Start the isolated test stack and verify its services"
"${test_stack[@]}" up --build --detach --wait --wait-timeout 120
"${test_stack[@]}" build verify
for service in api web postgres objects; do
  container=$("${test_stack[@]}" ps --quiet "$service")
  [[ -n "$container" ]]
  bindings=$(docker port "$container")
  [[ -z "$bindings" ]]
done
verify_phase contracts test_stack verify python tools/check_contracts.py
verify_phase alembic test_stack verify alembic current --check-heads
# Preserve due work across a real private scanner outage. The recreated service must drain it.
"${test_stack[@]}" stop recovery
verify_phase write test_stack -e EUREKA_SMOKE_PHASE=write verify

echo "Verify a separate development stack cannot see the test markers"
API_PORT=0 WEB_PORT=0 "${dev_stack[@]}" up --build --detach --wait --wait-timeout 120
api_address=$("${dev_stack[@]}" port api 8000)
web_address=$("${dev_stack[@]}" port web 3000)
[[ "$api_address" == 127.0.0.1:* ]]
[[ "$web_address" == 127.0.0.1:* ]]
for service in postgres objects; do
  container=$("${dev_stack[@]}" ps --quiet "$service")
  [[ -n "$container" ]]
  bindings=$(docker port "$container")
  [[ -z "$bindings" ]]
done
[[ "$(curl --fail --silent --show-error --max-time 5 "http://$api_address/healthz")" == '{"status":"ok"}' ]]
home=$(curl --fail --silent --show-error --max-time 5 "http://$web_address/")
[[ "$home" == *'<h1>Eureka</h1>'* ]]
verify_phase empty dev_stack verify

echo "Verify Worker shutdown and persistence after container recreation"
worker=$("${test_stack[@]}" ps --quiet worker)
"${test_stack[@]}" stop worker
docker logs "$worker" 2>&1 | grep -F worker_started
docker logs "$worker" 2>&1 | grep -F worker_stopped
[[ "$(docker inspect --format '{{.State.ExitCode}}' "$worker")" == 0 ]]
archive_services test-before-recreation "${test_stack[@]}" || { archive_failed=1; exit 1; }
"${test_stack[@]}" down --timeout 10
"${test_stack[@]}" up --detach --wait --wait-timeout 120
verify_phase persisted test_stack -e EUREKA_SMOKE_PHASE=persisted verify
