#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source tools/ci_compose_resources.sh
umask 077

case $# in
  0)
    suffix="${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
    project="eureka-m1-$suffix"
    ;;
  2)
    [[ $1 == --prebuilt && $2 == eureka-m1-* ]]
    project=$2
    ;;
  *)
    echo "Usage: $0 [--prebuilt eureka-m1-PROJECT]" >&2
    exit 2
    ;;
esac

require_fresh_project "$project"
state=$(mktemp -d)
export ARP_PORT=28443 ARP_OBJECTS_PORT=28444 WEB_PORT=23000
export ARP_ORIGIN="https://127.0.0.1:$ARP_PORT" ARP_OBJECTS="https://127.0.0.1:$ARP_OBJECTS_PORT"
export ARP_CA="$state/ca.pem" ARP_STATE="$state"
export EUREKA_WEB_ORIGIN="http://127.0.0.1:$WEB_PORT" PYTHONPATH=src
stack=(docker compose --env-file .env.example -f compose.yaml -f compose.private.yaml -p "$project")

# The final drill retires its source. Only use volumes created by this invocation.
existing_volumes=$(docker volume ls --format '{{.Name}}')
for volume in postgres objects deny-vault restore-objects private-config private-trust study-config m4-archive m4-key; do
  if grep -Fxq "${project}_$volume" <<< "$existing_volumes"; then
    rmdir -- "$state"
    echo "Refusing to run a retirement drill on existing $volume" >&2
    exit 1
  fi
done

cleanup() {
  local status=$? down_status=0
  trap - EXIT
  set +e
  if (( status != 0 )); then
    "${stack[@]}" ps --all
    "${stack[@]}" logs --no-color --tail=50 api private-objects private-workspace web worker recovery
  fi
  dispose_project "$project" "${stack[@]}"
  down_status=$?
  rm -f -- "$state"/{ca.pem,browser,owner,session.json,handoff.json,snapshot,stopped}
  rmdir -- "$state"
  exit "$((status != 0 ? status : down_status))"
}
trap cleanup EXIT

echo 'M1 Phase 1: empty PostgreSQL and S3, explicit bootstrap, private TLS and runtime'
"${stack[@]}" config --quiet
if (( $# == 0 )); then
  "${stack[@]}" build migrate web verify
fi
"${stack[@]}" up --detach --wait --wait-timeout 120 postgres objects deny-vault
"${stack[@]}" run --rm --no-deps migrate
"${stack[@]}" run --rm --no-deps material-buckets
"${stack[@]}" run --rm --no-deps private-bootstrap
"${stack[@]}" run --rm --no-deps private-bootstrap
"${stack[@]}" up --no-build --detach --wait --wait-timeout 120
for service in api:8443 private-objects:8443 web:3000; do
  [[ $("${stack[@]}" port "${service%:*}" "${service#*:}") == 127.0.0.1:* ]]
done
for service in postgres objects deny-vault private-workspace; do
  [[ -z $(docker port "$("${stack[@]}" ps --quiet "$service")") ]]
done
for name in 'ca:ca.pem' 'browser-code:browser' 'owner-token:owner'; do
  "${stack[@]}" exec -T api python -m eureka.private_runtime "${name%:*}" > "$state/${name#*:}"
done

pg() {
  "${stack[@]}" exec -T postgres sh -ec 'psql -X -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<< "$1"
}
snapshot() {
  pg "SELECT jsonb_build_object(
    'project',(SELECT to_jsonb(p) FROM project p), 'global',(SELECT to_jsonb(g) FROM global_gate g),
    'goals',(SELECT count(*) FROM research_goal), 'grants',(SELECT count(*) FROM grant_record),
    'artifacts',(SELECT jsonb_agg(to_jsonb(a) ORDER BY a.id) FROM artifact_version a),
    'tasks',(SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id) FROM task t),
    'runs',(SELECT jsonb_agg(to_jsonb(r) ORDER BY r.id) FROM run r),
    'ledger',(SELECT jsonb_agg(to_jsonb(l) ORDER BY l.run_id,l.account_id,l.kind,l.effect_id) FROM budget_ledger l),
    'deny',(SELECT jsonb_agg(to_jsonb(d) ORDER BY d.deny_id) FROM deny_confirmation d));"
}

if [[ -n ${EUREKA_CI_DIAGNOSTICS:-} ]]; then
  node tools/check_studio_browser.mjs "$EUREKA_WEB_ORIGIN/studio" "$EUREKA_CI_DIAGNOSTICS/browser" < "$state/browser"
fi

echo 'M1 Phase 2: protected Web login, authorized counter claim and S3 submit, durable revocation'
python3 tools/check_private.py submit
[[ $(pg "SELECT (SELECT count(*) FROM project)=1 AND (SELECT count(*) FROM research_goal)=1
  AND (SELECT count(*) FROM recovery_binding)=1 AND (SELECT count(*) FROM decision_wakeup)>0
  AND (SELECT count(*) FROM task WHERE state='SUBMITTED')=1
  AND (SELECT count(*) FROM run WHERE state='closed')=1
  AND (SELECT count(*) FROM lease)=1 AND NOT EXISTS(SELECT FROM lease WHERE closed_at IS NULL)
  AND NOT EXISTS(SELECT FROM budget_account a WHERE (a.spent,a.held,a.unknown_held) <>
    (SELECT coalesce(sum(spent_delta),0),coalesce(sum(held_delta),0),coalesce(sum(unknown_delta),0)
     FROM budget_ledger l WHERE (l.project_id,l.account_id)=(a.project_id,a.id)))
  AND (SELECT count(*) FROM artifact_version)=2
  AND (SELECT count(*) FROM deny_confirmation)=1
  AND NOT EXISTS (SELECT FROM budget_account WHERE held<>0 OR unknown_held<>0)
  AND NOT EXISTS (SELECT FROM domain_event e LEFT JOIN outbox o ON o.event_id=e.id WHERE o.id IS NULL);") == t ]]
[[ $("${stack[@]}" exec -T deny-vault psql -X -At -U vault_provisioner -d deny -c 'SELECT count(*) FROM deny_vault.entry') == 1 ]]
snapshot > "$state/snapshot"

echo 'M1 Phase 3: recreate normal services on the same volumes and verify authority, artifacts and ledger'
"${stack[@]}" stop web api private-objects private-workspace
"${stack[@]}" down --timeout 10
"${stack[@]}" up --no-build --detach --wait --wait-timeout 120
"${stack[@]}" run --rm --no-deps private-bootstrap
python3 tools/check_private.py persisted
cmp -s "$state/snapshot" <(snapshot)
"${stack[@]}" exec -T -e "COUNTER_RECEIPT=$(cat "$state/submission.json")" api python - <<'PY'
from contextlib import closing
import hashlib
import json
import os
import psycopg
from eureka.material_buckets import MATERIALS
from eureka.private_config import objects
from eureka.private_runtime import Deployment

d = Deployment.load()
project = d.config.ref("project")
receipt = json.loads(os.environ["COUNTER_RECEIPT"])
with psycopg.connect(d.connections.pg) as pg, closing(objects()) as s3:
    pg.execute("SELECT set_config('role','eureka_kernel_' || oid,true) FROM pg_database WHERE datname=current_database()")
    pg.execute("SELECT set_config('eureka.project_id',%s,true)", (str(project),))
    assert pg.execute("""SELECT t.state,e.aggregate_version FROM receipt c
        JOIN domain_event e ON (e.project_id,e.id)=(c.project_id,c.event_id)
        JOIN task t ON (t.project_id,t.id)=(e.project_id,e.aggregate_id)
        WHERE c.project_id=%s AND c.event_id=%s AND c.run_id=%s AND t.id=%s""",
        (project, receipt["receipt_id"], receipt["run_id"], receipt["task_id"]),
    ).fetchone() == ("SUBMITTED", receipt["row_version"])
    rows = pg.execute("SELECT id,object_version,sha256,byte_length FROM artifact_version WHERE project_id=%s", (project,)).fetchall()
    assert len(rows) == 2
    payloads = set()
    for ref, version, sha, size in rows:
        result = s3.get_object(Bucket=MATERIALS, Key=f"{project}/{ref}", VersionId=version)
        with closing(result["Body"]) as body:
            data = body.read(size + 1)
        assert len(data) == size and hashlib.sha256(data).hexdigest() == sha
        payloads.add(data)
    assert payloads == {b'{"observation":1}', b'{"count":1}'}
assert len(d.ledger.history().entries) == 1
print("M1 persisted: PostgreSQL submission receipt, exact S3 source and output versions, independent denial receipt")
PY

echo 'M4 stop the live candidate, retire its source and verify a paired recovery'
"${stack[@]}" up -d --wait --wait-timeout 60 --no-deps restore-objects
dr=("${stack[@]}" run -T --rm --no-deps -e VAULT_HOST=deny-vault
    -v "${project}_private-config:/run/eureka-private:ro")
"${dr[@]}" verify python - stop < tools/check_candidate_recovery.py
python3 tools/check_private.py stopped
"${stack[@]}" stop web private-workspace api private-objects worker recovery
for medium in m4-archive m4-key; do
  docker volume create --label "eureka.ci.recovery-project=$project" "${project}_$medium"
done
media=(-v "${project}_m4-archive:/run/m4-archive" -v "${project}_m4-key:/run/m4-key")
"${stack[@]}" run -T --rm --no-deps --user 0 "${media[@]}" verify \
  install -d -m 0700 -o 65532 -g 65532 /run/m4-archive /run/m4-key
"${dr[@]}" "${media[@]}" verify python - archive < tools/check_candidate_recovery.py
for phase in wrong-key recover; do
  "${dr[@]}" -v "${project}_m4-archive:/run/m4-archive:ro" -v "${project}_m4-key:/run/m4-key:ro" \
    verify python - "$phase" < tools/check_candidate_recovery.py
done
