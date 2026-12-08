#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
unset POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY MATERIAL_ACCESS_KEY MATERIAL_SECRET_KEY RECOVERY_PASSWORD COMPOSE_PROFILES
suffix="${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
lane=${1:-all}
case "$lane" in
  web-smoke|science|phases|all|stack|write-[123]|science-normal|science-method|science-missing|science-timeout) ;;
  *) echo "Unknown Compose lane: $lane" >&2; exit 2 ;;
esac
case "$lane" in stack|write-*|science-*) suffix="$suffix-$lane" ;; esac
write2_mode=baseline
if [[ $lane == write-2 ]]; then
  write2_mode=${EUREKA_WRITE2_MODE:-slim}
  case "$write2_mode" in
    baseline|slim) ;;
    *) echo "Unknown write-2 mode: $write2_mode" >&2; exit 2 ;;
  esac
  echo "Compose write-2 mode: $write2_mode"
fi
source tools/ci_compose_resources.sh
script_started=$SECONDS
test_project="eureka-s0-test-$suffix"
dev_project="eureka-s0-dev-$suffix"
private_project="eureka-m1-$suffix"
test_stack=(docker compose --env-file .env.test.example -f compose.yaml -p "$test_project")
dev_stack=(docker compose --env-file .env.example -f compose.yaml -f compose.override.yaml -p "$dev_project")
private_pid=
built_images=()
diagnostics=${EUREKA_CI_DIAGNOSTICS:-}
selection=${EUREKA_COMPOSE_SELECTION:-}
science_groups=(study method visibility)
if [[ -n $selection ]]; then
  # Command substitution propagates JSON and input errors with errexit.
  selected=$(python3 -c 'import json,sys; s=json.load(open(sys.argv[1]))["scenarios"]; print(" ".join(k for k in ("study","method","visibility") if s[k]["selected"]))' "$selection")
  read -ra science_groups <<< "$selected"
  if [[ $lane == science && ${#science_groups[@]} == 0 ]]; then
    echo "No research scenario has a dependency in this diff; see compose-inputs.json"
    exit 0
  fi
fi
if [[ -n $diagnostics ]]; then
  mkdir -p "$diagnostics"
  date -u +'%FT%TZ' > "$diagnostics/started.txt"
fi

run_suite() {
  local phase=$1
  shift
  local opts=() args=()
  if [[ -n $diagnostics ]]; then
    mkdir -p "$diagnostics/$phase"
    sudo chown 65532 "$diagnostics/$phase"
    opts=(-v "$diagnostics/$phase:/evidence")
    args=(--diagnostics-dir /evidence)
  fi
  if [[ $phase == write && -n $selection ]]; then
    opts+=(-v "$selection:/run/compose-inputs.json:ro")
    args+=(--write-coverage /run/compose-inputs.json)
  fi
  if [[ $phase == write && ( $lane == stack || $lane == write-* ) ]]; then
    args+=(--write-lane "$lane")
  fi
  "$@" run --rm "${opts[@]}" -e EUREKA_SMOKE_PHASE="$phase" verify python tools/run_integration.py "${args[@]}" tests/integration
}

cleanup() {
  local status=$? private_status=0 dev_status=0 test_status=0
  local cleanup_started=$SECONDS
  trap - EXIT
  set +e
  if [[ -n "$private_pid" ]]; then
    wait "$private_pid"
    private_status=$?
  fi
  if (( status != 0 )); then
    "${test_stack[@]}" ps --all
    "${dev_stack[@]}" ps --all
  fi
  local evidence_status=0
  if [[ -n $diagnostics ]]; then
    bash tools/ci_stack_evidence.sh "$diagnostics" "$test_project" .env.test.example "${built_images[*]}"
    evidence_status=$?
  fi
  dispose_project "$dev_project" "${dev_stack[@]}"
  dev_status=$?
  dispose_project "$test_project" "${test_stack[@]}"
  test_status=$?
  if [[ -n $diagnostics ]]; then
    printf '{"test_exit":%s,"private_exit":%s,"dev_cleanup":%s,"test_cleanup":%s,"evidence_exit":%s}\n' "$status" "$private_status" "$dev_status" "$test_status" "$evidence_status" > "$diagnostics/cleanup.json"
  fi
  echo "Compose cleanup completed in $((SECONDS - cleanup_started))s (total $((SECONDS - script_started))s)"
  for result in "$evidence_status" "$status" "$private_status" "$dev_status" "$test_status"; do
    if (( result != 0 )); then
      exit "$result"
    fi
  done
}
require_fresh_project "$test_project"
require_fresh_project "$dev_project"
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

check_studio_assets() {
  "${test_stack[@]}" exec -T web node --input-type=module <<'JS'
import assert from "node:assert/strict";
const origin = "http://127.0.0.1:3000";
  const page = await fetch(origin + "/research", {signal: AbortSignal.timeout(5000)});
assert.equal(page.status, 200);
const styles = [...(await page.text()).matchAll(/href="(\/_next\/static\/[^"]+\.css(?:\?[^"]*)?)"/g)];
assert.ok(styles.length, "Studio returned no stylesheet");
for (const url of new Set(styles.map(match => match[1]))) {
  const response = await fetch(origin + url, {signal: AbortSignal.timeout(5000)});
  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type") ?? "", /^text\/css/);
  assert.ok((await response.text()).trim().length);
}
console.log("Research HTTP 200; served", styles.length, "stylesheet references");
JS
}

if [[ $lane == web-smoke ]]; then
  "${test_stack[@]}" up --build --detach --no-deps --wait --wait-timeout 120 web
  built_images=(web:dev)
  check_studio_assets
  exit 0
fi

docker version --format 'Docker {{.Server.Version}} ({{.Server.Os}}/{{.Server.Arch}})'
docker compose version
echo "Available CPUs: $(getconf _NPROCESSORS_ONLN)"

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

build_started=$SECONDS
# Each science harness tags the runtime it consumes. Only study and method use Web.
targets=(migrate)
images=(python:dev)
if [[ $write2_mode != slim && ( $lane != science || ${science_groups[*]} != visibility ) ]]; then
  targets+=(web)
  images+=(web:dev)
fi
if [[ $lane != science* ]]; then
  targets+=(verify)
  images+=(verify:latest)
fi
echo "Build acceptance targets: ${targets[*]}"
"${test_stack[@]}" build "${targets[@]}"
built_images=("${images[@]}")
echo "M4 checkout=$(git rev-parse HEAD) candidate=${GITHUB_HEAD_REF:-local}"
sha256sum uv.lock apps/web/package-lock.json compose.yaml compose.private.yaml .env.example docs/standards/contracts/openapi.yaml
for image in "${images[@]}"; do
  docker image inspect --format '{{.Id}}' "$test_project-$image"
  if [[ $lane == phases || $lane == stack || $lane == all ]]; then
    docker image tag "$test_project-$image" "$dev_project-$image"
    docker image tag "$test_project-$image" "$private_project-$image"
  fi
done
echo "Acceptance images ready in $((SECONDS - build_started))s"

study_case() { bash tools/check_study_compose.sh "$test_project-python:dev" "$test_project-web:dev" "$1"; }
method_case() { bash tools/check_method_pilot_compose.sh "$test_project-python:dev" "$test_project-web:dev"; }
visibility_case() { bash tools/check_visibility_compose.sh "$test_project-python:dev" "$1"; }

# Each scenario still owns its volumes, network, bootstrap and cleanup. Only immutable
# images are shared on this runner. Groups balance the nine measured #69 durations.
case "$lane" in
  science-normal) study_case normal; study_case stop; exit 0 ;;
  science-method) method_case; study_case null; exit 0 ;;
  science-missing) study_case missing; visibility_case complete; exit 0 ;;
  science-timeout) visibility_case timeout; visibility_case failed; study_case budget; exit 0 ;;
esac
if [[ $lane == science || $lane == all ]]; then
  study_started=$SECONDS
  for group in "${science_groups[@]}"; do
    case "$group" in
      study) bash tools/check_study_compose.sh "$test_project-python:dev" "$test_project-web:dev" ;;
      method) bash tools/check_method_pilot_compose.sh "$test_project-python:dev" "$test_project-web:dev" ;;
      visibility)
        for scenario in complete timeout failed; do
          bash tools/check_visibility_compose.sh "$test_project-python:dev" "$scenario"
        done ;;
    esac
  done
  echo "Study acceptance completed in $((SECONDS - study_started))s"
fi
if [[ $lane == science ]]; then exit 0; fi

start_private() {
  (
    private_started=$SECONDS
    bash tools/check_private_compose.sh --prebuilt "$private_project" &&
      echo "Private acceptance completed in $((SECONDS - private_started))s"
  ) 2>&1 | sed -u 's/^/[M1] /' &
  private_pid=$!
}

if [[ $lane == stack ]]; then start_private; fi

echo "Start the isolated test stack and verify its services"
write_started=$SECONDS
if [[ $write2_mode == slim ]]; then
  # The isolated write-2 tests use the real DB and S3 but launch their own app clients.
  # Preserve the root schema and roles and provision buckets before verify starts.
  "${test_stack[@]}" up --no-build --detach --wait --wait-timeout 120 postgres objects
  "${test_stack[@]}" up --no-build --detach --no-deps migrate material-buckets
  # Compose wait can miss one-shots that exit before it looks for running containers.
  migration=$("${test_stack[@]}" ps --all --quiet migrate)
  buckets=$("${test_stack[@]}" ps --all --quiet material-buckets)
  bootstrap_status=$(timeout 120 docker wait "$migration" "$buckets")
  if [[ $bootstrap_status != $'0\n0' ]]; then
    printf 'Write bootstrap failed (migration, material buckets): %s\n' "$bootstrap_status" >&2
    exit 1
  fi
else
  "${test_stack[@]}" up --no-build --detach --wait --wait-timeout 120
fi
if [[ $lane == write-* ]]; then
  if [[ $write2_mode != slim ]]; then
    "${test_stack[@]}" stop recovery
  fi
  echo "Write services ready in $((SECONDS - write_started))s"
  suite_started=$SECONDS
  run_suite write "${test_stack[@]}"
  echo "Write suite completed in $((SECONDS - suite_started))s"
  exit 0
fi
check_studio_assets
for service in api web postgres objects; do
  container=$("${test_stack[@]}" ps --quiet "$service")
  [[ -n "$container" ]]
  bindings=$(docker port "$container")
  [[ -z "$bindings" ]]
done
"${test_stack[@]}" run --rm verify sh -ec '
  python tools/check_contracts.py
  alembic current --check-heads
'
probe_opts=() probe_args=()
if [[ -n $diagnostics ]]; then
  mkdir -p "$diagnostics/locks"
  sudo chown 65532 "$diagnostics/locks"
  probe_opts=(-v "$diagnostics/locks:/evidence")
  probe_args=(--output-json /evidence/stress.json)
fi
"${test_stack[@]}" run --rm "${probe_opts[@]}" verify python tools/measure_pg_locks.py --workers 4 --iterations 2 "${probe_args[@]}"
# Preserve due work across a real private scanner outage. The recreated service must drain it.
"${test_stack[@]}" stop recovery
run_suite write "${test_stack[@]}"
echo "Test stack write phase completed in $((SECONDS - write_started))s"

# Start private M1/M4 acceptance after write-phase DB shards finish so 4-core
# runners do not contend during parallel migrations; overlap it with the
# lightweight single-process empty and persisted checks instead.
if [[ $lane != stack ]]; then start_private; fi

echo "Verify a separate development stack cannot see the test markers"
empty_started=$SECONDS
API_PORT=0 WEB_PORT=0 "${dev_stack[@]}" up --no-build --detach --wait --wait-timeout 120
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
run_suite empty "${dev_stack[@]}"
echo "Development stack empty phase completed in $((SECONDS - empty_started))s"

echo "Verify Worker shutdown and persistence after container recreation"
persisted_started=$SECONDS
worker=$("${test_stack[@]}" ps --quiet worker)
"${test_stack[@]}" stop worker
docker logs "$worker" 2>&1 | grep -F worker_started
docker logs "$worker" 2>&1 | grep -F worker_stopped
[[ "$(docker inspect --format '{{.State.ExitCode}}' "$worker")" == 0 ]]
"${test_stack[@]}" down --timeout 10
"${test_stack[@]}" up --no-build --detach --wait --wait-timeout 120
run_suite persisted "${test_stack[@]}"
echo "Test stack persisted phase completed in $((SECONDS - persisted_started))s"

private_wait_started=$SECONDS
private_pid_to_wait=$private_pid
private_pid=
wait "$private_pid_to_wait"
echo "Private acceptance wait finished in $((SECONDS - private_wait_started))s (total $((SECONDS - script_started))s)"
