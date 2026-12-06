#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
unset POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY MATERIAL_ACCESS_KEY MATERIAL_SECRET_KEY RECOVERY_PASSWORD COMPOSE_PROFILES
suffix="${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
test_stack=(docker compose --env-file .env.test.example -f compose.yaml -p "eureka-s0-test-$suffix")
dev_stack=(docker compose --env-file .env.example -f compose.yaml -f compose.override.yaml -p "eureka-s0-dev-$suffix")

cleanup() {
  status=$?
  if (( status != 0 )); then
    "${test_stack[@]}" ps --all
    "${dev_stack[@]}" ps --all
  fi
  "${dev_stack[@]}" down --timeout 10
  "${test_stack[@]}" down --timeout 10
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

bash tools/check_private_compose.sh
bash tools/check_study_compose.sh

echo "Start the isolated test stack and verify its services"
"${test_stack[@]}" up --build --detach --wait --wait-timeout 120
"${test_stack[@]}" build verify
for service in api web postgres objects; do
  container=$("${test_stack[@]}" ps --quiet "$service")
  [[ -n "$container" ]]
  bindings=$(docker port "$container")
  [[ -z "$bindings" ]]
done
"${test_stack[@]}" run --rm verify python tools/check_contracts.py
"${test_stack[@]}" run --rm verify alembic current --check-heads
# Preserve due work across a real private scanner outage. The recreated service must drain it.
"${test_stack[@]}" stop recovery
"${test_stack[@]}" run --rm -e EUREKA_SMOKE_PHASE=write verify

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
"${dev_stack[@]}" run --rm verify

echo "Verify Worker shutdown and persistence after container recreation"
worker=$("${test_stack[@]}" ps --quiet worker)
"${test_stack[@]}" stop worker
docker logs "$worker" 2>&1 | grep -F worker_started
docker logs "$worker" 2>&1 | grep -F worker_stopped
[[ "$(docker inspect --format '{{.State.ExitCode}}' "$worker")" == 0 ]]
"${test_stack[@]}" down --timeout 10
"${test_stack[@]}" up --detach --wait --wait-timeout 120
"${test_stack[@]}" run --rm -e EUREKA_SMOKE_PHASE=persisted verify
