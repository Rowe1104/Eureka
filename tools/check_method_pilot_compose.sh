#!/usr/bin/env bash
# M6-05 acceptance through the normal private host and isolated PostgreSQL/S3.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
project="eureka-method-pilot-${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
stack=(docker compose --env-file .env.example -f compose.yaml -f compose.private.yaml --profile study -p "$project")
pg() { "${stack[@]}" exec -T postgres sh -ec 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<< "$1"; }
await_fact() {
  local deadline=$((SECONDS + 90))
  until [[ $(pg "$1") == t ]]; do
    (( SECONDS < deadline )) || { echo "M6-05 timed out: $1" >&2; return 1; }
    sleep 1
  done
}
cleanup() {
  local status=$?
  if (( status )); then "${stack[@]}" logs --tail=40 private-study worker recovery; fi
  "${stack[@]}" down --timeout 5
  return "$status"
}
check() { "${stack[@]}" exec -T private-study python - "$@" < tools/check_method_pilot.py; }
trap cleanup EXIT
if [[ -n ${1:-} ]]; then docker image tag "$1" "$project-python:dev"; else "${stack[@]}" build migrate; fi
"${stack[@]}" up -d --wait postgres objects deny-vault
"${stack[@]}" run --rm --no-deps migrate
"${stack[@]}" run --rm --no-deps material-buckets
input='{"previous":10,"current":14,"previous_score":10,"current_score":17,"previous_config":"input@1","current_config":"unknown"}'
"${stack[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --study "$input" --configuration-lab
"${stack[@]}" run --rm -T --no-deps private-bootstrap python - roles < tools/check_method_pilot.py
"${stack[@]}" up -d --no-deps worker recovery private-study
await_fact "SELECT EXISTS(SELECT FROM event_followup WHERE terminal_reason='study:missing_method')"
check admit "$(<docs/开发基线/contracts/method-strategy.schema.json)"
await_fact "SELECT count(*)=1 FROM event_followup WHERE terminal_reason='study:method_result_ready'"
check approve
await_fact "SELECT count(*)=2 FROM event_followup WHERE terminal_reason='study:method_result_ready'"
check pilot

# Keep the application from claiming the next permit so the fixture can check
# revocation against a real, live lease before any method invocation starts.
"${stack[@]}" stop private-study
"${stack[@]}" run --rm -T --no-deps private-study python - admit-revocation < tools/check_method_pilot.py
await_fact "SELECT EXISTS(SELECT FROM research_permit WHERE state='ISSUED')"
"${stack[@]}" run --rm -T --no-deps private-study python - revoke < tools/check_method_pilot.py
"${stack[@]}" up -d --no-deps private-study
before=$(check evidence)
event=$(pg "SELECT event_id FROM event_followup WHERE terminal_reason='study:missing_method'")
project_id=$(pg "SELECT id FROM project")
namespace=$(pg 'SELECT gen_random_uuid()')
"${stack[@]}" exec -T worker python -m eureka.worker repair "$project_id" "$event"
"${stack[@]}" exec -T worker python -m eureka.worker rebuild "$project_id" "$namespace"
await_fact "SELECT EXISTS(SELECT FROM event_projection WHERE namespace='projection:'||replace('$namespace','-',''))
             AND NOT EXISTS(SELECT FROM outbox WHERE delivered_at IS NULL)"
[[ $(check evidence) == "$before" ]]
"${stack[@]}" stop private-study
# Simulate loss of the Research handler acknowledgement after the gap and results committed.
pg "UPDATE event_followup SET terminal_reason='awaiting_handler'
    WHERE consumer='Research' AND terminal_reason IN ('study:missing_method','study:method_result_ready')"
"${stack[@]}" down --timeout 5
"${stack[@]}" up -d --wait postgres objects deny-vault
"${stack[@]}" up -d --wait --no-deps worker recovery private-study
await_fact "SELECT count(*)=3 FROM event_followup WHERE consumer='Research'
    AND terminal_reason IN ('study:missing_method','study:method_result_ready')"
[[ $(check evidence) == "$before" ]]
echo "M6-05 PASS projection replay and same-volume restart $before"
