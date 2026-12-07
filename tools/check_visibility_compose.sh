#!/usr/bin/env bash
# Start one private, synthetic deployment. The application owns all research writes.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source tools/ci_compose_resources.sh
scenario=${2:-complete}
case "$scenario" in complete|timeout|failed) ;; *) exit 2 ;; esac
project="eureka-visibility-$scenario-${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
stack=(docker compose --env-file .env.example -f compose.yaml -f compose.private.yaml --profile study -p "$project")
pg() { "${stack[@]}" exec -T postgres sh -ec 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<< "$1"; }
cleanup() {
  local status=${1:-0} cleanup_status=0
  if ((status)); then "${stack[@]}" logs --tail=20 private-study worker recovery; fi
  dispose_project "$project" "${stack[@]}" || cleanup_status=$?
  return "$((status != 0 ? status : cleanup_status))"
}
require_fresh_project "$project"
trap 'status=$?; trap - EXIT; set +e; cleanup "$status"; exit $?' EXIT
if [[ -n ${1:-} ]]; then docker image tag "$1" "$project-python:dev"; else "${stack[@]}" build migrate; fi
"${stack[@]}" up -d --wait postgres objects deny-vault
"${stack[@]}" run --rm --no-deps migrate
"${stack[@]}" run --rm --no-deps material-buckets
"${stack[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --failure-visibility
if [[ $scenario == timeout ]]; then
  # The test clock expires only the second arm before its first action.
  pg "CREATE FUNCTION expire_one_arm() RETURNS trigger LANGUAGE plpgsql AS
      'BEGIN IF (SELECT count(*) FROM experiment_session)=1 THEN NEW.expires_at=clock_timestamp()+interval ''2 seconds''; END IF; RETURN NEW; END;';
      CREATE TRIGGER timeout_arm BEFORE INSERT ON experiment_session FOR EACH ROW EXECUTE FUNCTION expire_one_arm();
      CREATE FUNCTION delay_open_ack() RETURNS trigger LANGUAGE plpgsql AS
        'BEGIN IF NEW.expires_at < clock_timestamp()+interval ''3 seconds'' THEN PERFORM pg_sleep(2.1); END IF; RETURN NULL; END;';
      CREATE CONSTRAINT TRIGGER delay_arm_ack AFTER INSERT ON experiment_session
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION delay_open_ack()"
fi
"${stack[@]}" up -d --no-deps worker recovery private-study
if [[ $scenario == failed ]]; then
  until [[ $(pg 'SELECT EXISTS(SELECT FROM sample_terminal WHERE completed)') == t ]]; do
    ((SECONDS < 180))
    sleep 0.4
  done
  # Simulate the Run deadline while the batch still has unassigned actions.
  pg "UPDATE lease SET expires_at=clock_timestamp() WHERE closed_at IS NULL AND task_id IN(SELECT id FROM task WHERE formal)"
fi
deadline=$((SECONDS + 480))
until [[ $(pg "SELECT count(*) FROM event_followup WHERE terminal_reason='study:analyzed'") == 1 ]]; do
  (( SECONDS < deadline ))
  [[ $(pg "SELECT count(*) FROM event_followup WHERE terminal_reason LIKE 'study:parked:%'") == 0 ]]
  sleep 2
done
ids=$(pg "SELECT id,snapshot_id FROM confirmation_analysis WHERE mode='formal'")
IFS='|' read -r analysis snapshot <<< "$ids"
[[ -n $analysis && -n $snapshot ]]
if [[ $scenario == complete ]]; then
  [[ $(pg 'SELECT count(*) FROM knowledge_revision') == 0 ]]
else
  [[ $(pg "SELECT count(*) FROM knowledge_revision k
    JOIN claim_receipt r ON (r.project_id,r.result_id,r.event_id)=(k.project_id,k.revision_id,k.event_id)
    JOIN confirmation_analysis a ON a.project_id=k.project_id AND a.id='$analysis'
    JOIN frozen_snapshot f ON (f.project_id,f.id)=(a.project_id,a.snapshot_id)
    WHERE k.scope='private failure visibility / inconclusive' AND k.visibility='restricted'
    AND k.judgment_id IS NULL AND k.source_refs=jsonb_build_array(
      f.archive->'source_version'->>'id', a.id::text, f.id::text)
    AND a.report->>'verdict'='insufficient'") == 1 ]]
  pg "SELECT k.revision_id,r.command_id,r.event_id,f.id,f.digest,f.package->>'method',
    f.package->>'method_sha256',f.archive->'source_version'
    FROM knowledge_revision k JOIN claim_receipt r
    ON (r.project_id,r.result_id,r.event_id)=(k.project_id,k.revision_id,k.event_id)
    JOIN frozen_snapshot f ON f.project_id=k.project_id AND f.id='$snapshot'"
fi
measure() { pg "SELECT jsonb_build_array((SELECT count(*) FROM confirmed_unit),(SELECT count(*) FROM experiment_action),
   (SELECT count(*) FROM run),(SELECT count(*) FROM budget_ledger),(SELECT sum(spent) FROM budget_account),
   (SELECT count(*) FROM evidence_judgment),(SELECT count(*) FROM knowledge_revision))"; }
if [[ $scenario == failed ]]; then
  [[ $(pg "SELECT count(*) FROM task WHERE formal AND state='FAILED'") == 1 ]]
  [[ $(pg "SELECT count(*) FROM domain_event e JOIN task t
        ON (t.project_id,t.id)=(e.project_id,e.aggregate_id)
        WHERE e.event_type='Task.Failed' AND t.formal") == 1 ]]
  [[ $(pg 'SELECT count(*) FROM evidence_judgment') == 0 ]]
  [[ $(pg "SELECT count(*) FROM confirmation_analysis WHERE report->>'batch_stop'='Task.Failed'
        AND report->>'verdict'='insufficient' AND jsonb_array_length(inputs)=128
        AND (report->>'received')::int BETWEEN 1 AND 127") == 1 ]]
  before=$(measure)
  cli=("${stack[@]}" run --rm -T --no-deps private-study python -m eureka.private_study replay --analysis "$analysis" --snapshot "$snapshot")
  result=$("${cli[@]}")
  [[ $("${cli[@]}") == "$result" && $(measure) == "$before" ]]
  [[ $(pg "SELECT count(*) FROM confirmation_analysis WHERE mode='recompute' AND report->>'new_units'='0'") == 1 ]]
  echo "$result"
  echo "PASS terminal Run preserves the frozen denominator; snapshot=$snapshot analysis=$analysis"
  exit 0
fi
actions=128
units=64
if [[ $scenario == timeout ]]; then
  actions=127
  units=63
  [[ $(pg "SELECT count(*) FROM sample_terminal WHERE NOT completed AND reason='expired'") == 1 ]]
fi
# Every scored slot must trace to its exact allocation, menu choice, live action and receipt.
[[ $(pg "SELECT count(*) FROM confirmation_analysis n CROSS JOIN LATERAL jsonb_array_elements(n.inputs) r
  JOIN confirmation_sample a ON a.id=(r->>'sample')::uuid AND a.unit_id=(r->>'unit')::uuid
     AND a.source_id=(r->>'source')::uuid AND a.ordinal=(r->>'ordinal')::int AND a.arm=r->>'arm'
  JOIN confirmation_batch b ON b.id=a.batch_id JOIN frozen_snapshot f ON f.id=b.snapshot_id
  JOIN sample_session x ON x.sample_id=a.id AND x.session_id=(r->>'session')::uuid AND x.run_id=(r->>'run')::uuid
  JOIN experiment_session s ON s.id=x.session_id AND s.action_limit=1 AND s.attempt_limit=1
  JOIN sample_terminal z ON z.session_id=s.id AND z.completed AND z.reason=r->>'terminal'
  JOIN experiment_action act ON act.session_id=s.id AND act.id=(r->>'action')::uuid AND act.state='COMMITTED' AND act.receipt IS NOT NULL
  JOIN confirmation_scores sc ON sc.batch_id=b.id
  WHERE n.id='$analysis' AND n.batch_id=b.id AND n.snapshot_id=f.id AND f.frozen_at<b.allocated_at AND b.allocated_at<sc.scored_at") == "$actions" ]]
[[ $(pg "SELECT count(*) FROM confirmation_analysis n JOIN frozen_snapshot f ON f.id=n.snapshot_id
  JOIN artifact_version src ON src.id=(f.archive->'source_version'->>'id')::uuid
    AND src.object_version=f.archive->'source_version'->>'version' AND src.sha256=f.archive->'source_version'->>'sha256'
  JOIN source_edge edge ON edge.input_id=src.id JOIN artifact_version result ON result.id=edge.output_id
  JOIN task_validation v ON v.run_id=result.producer_run AND v.passed
  WHERE n.id='$analysis' AND result.producer_run=(n.inputs->0->>'run')::uuid") == 1 ]]
before=$(measure)
cli=("${stack[@]}" run --rm -T --no-deps private-study python -m eureka.private_study replay --analysis "$analysis")
if bad=$("${cli[@]}" --snapshot 00000000-0000-0000-0000-000000000000 2>&1); then exit 1; fi
grep -F visibility_snapshot_mismatch <<< "$bad"
[[ $(pg 'SELECT count(*) FROM confirmation_analysis') == 1 ]]
"${cli[@]}" --snapshot "$snapshot"
result=$("${cli[@]}" --snapshot "$snapshot")
python3 -c 'import json,sys
d=json.load(sys.stdin); r=d["report"]; c=r["counts"]; out=r["evp_output"]
u=int(sys.argv[1]); actions=int(sys.argv[2]); timed_out=64-u
assert (r["screened"],r["zero_opportunity"],out["eligible_units"],out["included_units"])==(65,1,64,u)
assert [(c[a]["assigned"],c[a]["valid"],c[a]["repeat"],c[a]["new"]) for a in ("hidden","visible")]==[(64,64,48,16),(64,u,0,u)]
assert c["visible"]["stopped"]==timed_out and c["hidden"]["stopped"]==0
assert (r["effect"],r["verdict"],d["original_new_units"],r["new_units"],r["difference"],r["within_tolerance"])==((48-timed_out)/u,"insufficient" if timed_out else "support",u,0,0,True)
assert r["evp_receipt"]["project_ref"]==d["project"] and r["evp_snapshot"]==d["snapshot"]
assert r["cost"]=={k:{"settled":actions,"unknown":0} for k in ("action","world_tick")}' "$units" "$actions" <<< "$result"
[[ $(measure) == "$before" && $(pg 'SELECT count(*) FROM confirmed_unit') == "$units" ]]
[[ $(pg "SELECT count(*) FROM confirmation_analysis WHERE mode='recompute'") == 1 ]]
[[ $(pg 'SELECT count(*) FROM evidence_judgment') == 0 ]]
echo "PASS snapshot=$snapshot analysis=$analysis original/recompute=1/1 actions=$actions engineering_pairs=$units human_units=0"
