#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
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

state=$(mktemp -d)
export ARP_PORT=28443 ARP_OBJECTS_PORT=28444 WEB_PORT=23000
export ARP_ORIGIN="https://127.0.0.1:$ARP_PORT" ARP_OBJECTS="https://127.0.0.1:$ARP_OBJECTS_PORT"
export ARP_CA="$state/ca.pem" ARP_STATE="$state"
export EUREKA_WEB_ORIGIN="http://127.0.0.1:$WEB_PORT" PYTHONPATH=src
stack=(docker compose --env-file .env.example -f compose.yaml -f compose.private.yaml -p "$project")

cleanup() {
  local status=$? down_status=0
  trap - EXIT
  set +e
  if (( status != 0 )); then
    "${stack[@]}" ps --all
    "${stack[@]}" logs --no-color --tail=50 api private-objects private-workspace web worker recovery
  fi
  "${stack[@]}" down --timeout 10
  down_status=$?
  rm -f -- "$state"/{ca.pem,browser,owner,session.json,handoff.json,snapshot,stopped}
  rmdir -- "$state"
  exit "$((status != 0 ? status : down_status))"
}
trap cleanup EXIT

echo 'M1 Phase 1: empty PostgreSQL and S3, explicit bootstrap, private TLS and runtime'
"${stack[@]}" config --quiet
if (( $# == 0 )); then
  "${stack[@]}" build migrate web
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

echo 'M1 Phase 2: protected Web login, authorized counter claim and S3 submit, durable revocation'
python3 tools/check_private.py submit
[[ $(pg "SELECT (SELECT count(*) FROM project)=1 AND (SELECT count(*) FROM research_goal)=1
  AND (SELECT count(*) FROM recovery_binding)=1 AND (SELECT count(*) FROM decision_wakeup)>0
  AND (SELECT count(*) FROM task WHERE state='SUBMITTED')=1
  AND (SELECT count(*) FROM run WHERE state='closed')=1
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
"${stack[@]}" exec -T api python - <<'PY'
from contextlib import closing
import hashlib
import psycopg
from eureka.material_buckets import MATERIALS
from eureka.private_config import objects
from eureka.private_runtime import Deployment

d = Deployment.load()
project = d.config.ref("project")
with psycopg.connect(d.connections.pg) as pg, closing(objects()) as s3:
    pg.execute("SELECT set_config('role','eureka_kernel_' || oid,true) FROM pg_database WHERE datname=current_database()")
    pg.execute("SELECT set_config('eureka.project_id',%s,true)", (str(project),))
    rows = pg.execute("SELECT id,object_version,sha256,byte_length FROM artifact_version WHERE project_id=%s", (project,)).fetchall()
    assert len(rows) == 2
    for ref, version, sha, size in rows:
        result = s3.get_object(Bucket=MATERIALS, Key=f"{project}/{ref}", VersionId=version)
        with closing(result["Body"]) as body:
            data = body.read(size + 1)
        assert len(data) == size and hashlib.sha256(data).hexdigest() == sha
assert len(d.ledger.history().entries) == 1
print("M1 persisted: project, source and output object versions, independent denial receipt")
PY
