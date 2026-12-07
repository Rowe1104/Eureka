#!/usr/bin/env bash
# The harness only supplies the initial public data, changes availability, stops or replays.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source tools/ci_compose_resources.sh
suffix="${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
pg() { "${stack[@]}" exec -T postgres sh -ec 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<< "$1"; }
await_fact() {
  local deadline=$((SECONDS + 110))
  if [[ -n ${observation_end:-} ]] && (( observation_end < deadline )); then deadline=$observation_end; fi
  until [[ $(pg "$1") == t ]]; do
    if (( SECONDS >= deadline )); then
      echo "M2 missing fact $1"
      pg "SELECT consumer,terminal_reason,failures,count(*) FROM event_followup GROUP BY 1,2,3 ORDER BY 1,2"
      pg "SELECT id,result FROM decision_round ORDER BY version DESC LIMIT 1"
      return 1
    fi
    sleep 1
  done
}
sample() {
  pg "SELECT jsonb_build_object('elapsed_seconds',$((SECONDS - observation_start)),
    'phase','$1','accepted',(SELECT count(*) FROM task WHERE state='ACCEPTED'),
    'decision_rounds',(SELECT count(*) FROM decision_round),
    'ready',(SELECT count(*) FROM task WHERE state='READY'),
    'pending_outbox',(SELECT count(*) FROM outbox WHERE delivered_at IS NULL),
    'terminal_outbox',(SELECT count(*) FROM outbox WHERE terminal_reason IS NOT NULL),
    'study_retries',(SELECT count(*) FROM event_followup WHERE terminal_reason LIKE 'study:retry:%'),
    'parked',(SELECT count(*) FROM event_followup WHERE terminal_reason LIKE 'study:parked:%'),
    'unknown_actions',(SELECT count(*) FROM experiment_action WHERE state='UNKNOWN'))"
}
snapshot() {
  pg "SELECT jsonb_build_array((SELECT count(*) FROM task),(SELECT count(*) FROM research_permit),
    (SELECT count(*) FROM research_proposal),(SELECT count(*) FROM run),(SELECT count(*) FROM confirmed_unit),
    (SELECT count(*) FROM evidence_judgment),(SELECT count(*) FROM knowledge_revision),
    (SELECT count(*) FROM budget_ledger),
    (SELECT jsonb_agg(to_jsonb(b) ORDER BY id) FROM budget_account b))"
}
cleanup() {
  local status=${1:-0} cleanup_status=0
  if ((status!=0)); then
    "${stack[@]}" logs --no-color --tail=35 private-study recovery worker private-workspace web api
  fi
  dispose_project "eureka-m2-$scenario-$suffix" "${stack[@]}" || cleanup_status=$?
  return "$((status != 0 ? status : cleanup_status))"
}
runtime_image=${1:-}
web_image=${2:-}
scenarios=(normal null missing budget stop)
if [[ -n ${3:-} ]]; then
  case "$3" in normal|null|missing|budget|stop) scenarios=("$3") ;; *) exit 2 ;; esac
fi
for scenario in "${scenarios[@]}"; do
  unset observation_end
  stack=(docker compose --env-file .env.example -f compose.yaml -f compose.private.yaml
         --profile study -p "eureka-m2-$scenario-$suffix")
  require_fresh_project "eureka-m2-$scenario-$suffix"
  trap 'status=$?; trap - EXIT; set +e; cleanup "$status"; exit $?' EXIT
  echo "M2 study scenario=$scenario"
  "${stack[@]}" up --detach --wait postgres objects deny-vault
  if [[ -z $runtime_image ]]; then
    "${stack[@]}" build migrate
    runtime_image="eureka-m2-$scenario-$suffix-python:dev"
  else
    docker image tag "$runtime_image" "eureka-m2-$scenario-$suffix-python:dev"
  fi
  "${stack[@]}" run --rm --no-deps migrate
  "${stack[@]}" run --rm --no-deps material-buckets
  score=17 config=input@1 cap=2
  if [[ $scenario == null ]]; then score=11; fi
  if [[ $scenario == missing ]]; then config=unknown; fi
  if [[ $scenario == budget ]]; then cap=1; fi
  input=$(printf '{"previous":10,"current":14,"previous_score":10,"current_score":%d,"previous_config":"input@1","current_config":"%s"}' "$score" "$config")
  "${stack[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --study "$input" --action-limit "$cap"
  if [[ $scenario == normal ]]; then
    "${stack[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --study "$input" --action-limit "$cap"
    if "${stack[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --study "$input" --action-limit 1; then
      echo 'M2 accepted a changed study bootstrap' >&2
      exit 1
    fi
    pg "UPDATE executor_profile SET online=false"
    # Lose the immediate settlement transaction after the control world's durable receipt.
    # Recovery can still settle UNKNOWN and resume the original delegated session.
    pg "CREATE FUNCTION study_receipt_fault() RETURNS trigger LANGUAGE plpgsql AS
        'BEGIN RAISE EXCEPTION ''injected receipt acknowledgement loss''; END;';
        CREATE TRIGGER study_receipt_fault BEFORE UPDATE ON experiment_action FOR EACH ROW
        WHEN (OLD.delta=-1 AND OLD.state='INTENT' AND NEW.state='COMMITTED')
        EXECUTE FUNCTION study_receipt_fault()"
    observation_start=$SECONDS
    observation_end=$((observation_start + 180))
    sample start
    "${stack[@]}" up -d --wait --no-deps worker recovery private-study
    await_fact "SELECT EXISTS(SELECT FROM decision_round WHERE snapshot::text LIKE '%no_executor%')
      AND NOT EXISTS(SELECT FROM run) AND NOT EXISTS(SELECT FROM research_permit)"
    "${stack[@]}" stop objects
    pg "UPDATE executor_profile SET online=true"
    await_fact "SELECT EXISTS(SELECT FROM domain_event WHERE event_type='ResearchPermit.Issued')"
    await_fact "SELECT EXISTS(SELECT FROM event_followup WHERE failures>0 AND retry_at IS NOT NULL)"
    sample storage_outage
    node=$("${stack[@]}" ps -q private-study)
    "${stack[@]}" stop private-study
    "${stack[@]}" up -d --wait --no-deps objects
    "${stack[@]}" up -d --no-deps --force-recreate private-study
    [[ $node != "$("${stack[@]}" ps -q private-study)" ]]
  elif [[ $scenario == stop ]]; then
    "${stack[@]}" up -d --no-deps worker recovery
    await_fact "SELECT EXISTS(SELECT FROM research_permit WHERE state='ISSUED')
      AND NOT EXISTS(SELECT FROM run)"
    "${stack[@]}" exec -T postgres sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/study-before-pause.dump'
  else
    "${stack[@]}" up -d --no-deps worker recovery private-study
  fi
  case "$scenario" in
    normal)
      await_fact "SELECT EXISTS(SELECT FROM event_followup WHERE terminal_reason='study:judged')"
      [[ $("${stack[@]}" exec -T private-study python -m eureka.private_study method-gaps) == '[]' ]]
      pg "SELECT id,assessment,independent_units,cost_units,source_refs FROM evidence_judgment"
      await_fact "SELECT (SELECT count(*) FROM task WHERE state='ACCEPTED')=3
        AND (SELECT count(*) FROM run WHERE state='closed')=3
        AND (SELECT count(*) FROM research_permit WHERE state='CONSUMED')=3
        AND (SELECT count(*) FROM task_validation WHERE passed)=3
        AND (SELECT count(*) FROM confirmed_unit)=1 AND (SELECT count(*) FROM confirmation_sample)=2
        AND (SELECT count(*) FROM frozen_snapshot f JOIN confirmation_batch b ON b.snapshot_id=f.id
             JOIN confirmation_scores s ON s.batch_id=b.id WHERE f.frozen_at<b.allocated_at AND b.allocated_at<s.scored_at)=1
        AND (SELECT count(*) FROM evidence_judgment WHERE assessment='inconclusive' AND independent_units=1)=1
        AND NOT EXISTS(SELECT FROM evidence_judgment WHERE assessment='supports')
        AND EXISTS(SELECT FROM domain_event WHERE event_type='Conflict.Detected')
        AND EXISTS(SELECT FROM domain_event r JOIN domain_event a ON a.project_id=r.project_id
          AND a.aggregate_id::text=convert_from(r.payload_bytes,'UTF8')::jsonb->>'action'
          WHERE r.event_type='Session.Resumed' AND a.event_type='Action.Reconciled')
        AND (SELECT count(*) FROM budget_account WHERE unit_ref IN ('action','world_tick') AND spent=2)=2
        AND NOT EXISTS(SELECT FROM budget_account WHERE held<>0 OR unknown_held<>0)
        AND (SELECT count(*) FROM action_dispatch d JOIN budget_ledger l USING(project_id,effect_id)
          WHERE l.kind='settle' AND l.spent_delta=1 AND l.unknown_delta=-1)=4
        AND NOT EXISTS(SELECT FROM domain_event e LEFT JOIN outbox o ON e.id=o.event_id WHERE o.id IS NULL)"
      # Compare the exact bytes from every immutable output with the preregistered measurements.
      "${stack[@]}" exec -T private-study python - <<'PY'
import json
from eureka.private_runtime import Deployment
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.domain.authority import Scope
from eureka.dare.postgres import PostgresAuthority
d=Deployment.load()
ctx=d.config.context("staff")
with PostgresAuthority(d.connections.pg)._authorized(ctx,Scope.RESEARCH_READ) as (db,_,_):
    rows=db.execute("""SELECT i.package->>'task_type',a.id,a.object_version,a.sha256,a.byte_length,a.media_type,a.schema_id
      FROM artifact_version a JOIN run r ON (r.project_id,r.id)=(a.project_id,a.producer_run)
      JOIN decision_task t ON (t.project_id,t.task_id)=(r.project_id,r.task_id)
      JOIN research_intent i ON (i.project_id,i.id)=(t.project_id,t.intent_id)
      JOIN source_edge e ON (a.project_id,a.id)=(e.project_id,e.output_id)
      WHERE a.project_id=%s AND e.input_id=%s""",(ctx.project,d.config.ref("study/source"))).fetchall()
    assert len(rows)==3
    print("M2 source versions",[(r[0],str(r[1]),r[2],r[3]) for r in rows])
assert {name:json.loads(d.store.read(ctx.project,MaterialObject(*obj)))["count"] for name,*obj in rows}=={"observe":7,"rescore":4,"confirm":2}
PY
      before=$(snapshot)
      event=$(pg "SELECT event_id FROM event_followup WHERE terminal_reason='study:judged'")
      project=$(pg 'SELECT id FROM project')
      "${stack[@]}" exec -T worker python -m eureka.worker repair "$project" "$event"
      namespace=$(pg 'SELECT gen_random_uuid()')
      "${stack[@]}" exec -T worker python -m eureka.worker rebuild "$project" "$namespace"
      await_fact "SELECT EXISTS(SELECT FROM event_projection WHERE namespace='projection:'||replace('$namespace','-',''))
        AND NOT EXISTS(SELECT FROM outbox WHERE delivered_at IS NULL)"
      [[ $(snapshot) == "$before" ]]
      sample drained
      # Keep consumers live through three additional five-second idle intervals.
      for _ in 1 2 3; do
        sleep 5
        sample idle
        [[ $(snapshot) == "$before" ]]
      done
      (( SECONDS <= observation_end ))
      [[ $(pg "SELECT NOT EXISTS(SELECT FROM outbox WHERE delivered_at IS NULL OR terminal_reason IS NOT NULL)
        AND NOT EXISTS(SELECT FROM event_followup WHERE terminal_reason LIKE 'study:parked:%'
          OR terminal_reason LIKE 'study:retry:%')
        AND NOT EXISTS(SELECT FROM experiment_action WHERE state='UNKNOWN')
        AND NOT EXISTS(SELECT FROM task WHERE state='READY')") == t ]]
      for service in worker recovery private-study; do
        [[ $(docker inspect --format '{{.State.Running}}' "$("${stack[@]}" ps -q "$service")") == true ]]
      done
      echo "M4 observed_seconds=$((SECONDS - observation_start)) idle_min_seconds=15 limit_seconds=180"
      unset observation_end
      ;;
    null)
      await_fact "SELECT EXISTS(SELECT FROM event_followup WHERE terminal_reason='study:watch')
        AND (SELECT count(*) FROM task WHERE state='ACCEPTED')=1 AND NOT EXISTS(SELECT FROM confirmed_unit)"
      ;;
    missing)
      waiting="SELECT (SELECT count(*) FROM research_intent WHERE status='missing_method')=1
        AND (SELECT count(*) FROM event_followup WHERE terminal_reason='study:missing_method')=1
        AND (SELECT count(*) FROM task WHERE state='ACCEPTED')=1
        AND (SELECT count(*) FROM run WHERE state='closed')=1
        AND (SELECT count(*) FROM research_permit WHERE state='CONSUMED')=1
        AND NOT EXISTS(SELECT FROM method_candidate) AND NOT EXISTS(SELECT FROM method_compile)
        AND NOT EXISTS(SELECT FROM frozen_snapshot) AND NOT EXISTS(SELECT FROM confirmed_unit)"
      await_fact "$waiting"
      project=$(pg 'SELECT id FROM project')
      event=$(pg "SELECT event_id FROM event_followup WHERE terminal_reason='study:missing_method'")
      gaps=("${stack[@]}" exec -T private-study python -m eureka.private_study method-gaps)
      report=$("${gaps[@]}")
      intent=$(pg "SELECT id FROM research_intent WHERE status='missing_method'")
      if denied=$("${stack[@]}" exec -T private-study python -m eureka.private_study method-propose --intent "$intent" 2>&1); then exit 1; fi
      grep -F 'method_lab_unavailable' <<< "$denied"
      "${stack[@]}" exec -T private-study python - "$report" \
        "$(<docs/standards/contracts/method-strategy.schema.json)" < tools/check_method_gap.py
      before=$(snapshot)
      "${stack[@]}" exec -T worker python -m eureka.worker repair "$project" "$event"
      namespace=$(pg 'SELECT gen_random_uuid()')
      "${stack[@]}" exec -T worker python -m eureka.worker rebuild "$project" "$namespace"
      await_fact "SELECT EXISTS(SELECT FROM event_projection WHERE namespace='projection:'||replace('$namespace','-',''))
        AND NOT EXISTS(SELECT FROM outbox WHERE delivered_at IS NULL)"
      [[ $("${gaps[@]}") == "$report" && $(snapshot) == "$before" ]]
      "${stack[@]}" stop private-study
      # Simulate loss of the handler acknowledgement after its proposal transaction committed.
      pg "UPDATE event_followup SET terminal_reason='awaiting_handler' WHERE event_id='$event' AND consumer='Research'"
      "${stack[@]}" down --timeout 5
      "${stack[@]}" up -d --wait postgres objects deny-vault
      "${stack[@]}" up -d --wait --no-deps worker recovery private-study
      await_fact "$waiting"
      [[ $("${gaps[@]}") == "$report" && $(snapshot) == "$before" ]]
      echo "M6-04 PASS waits after projection replay and same-volume restart $report"
      ;;
    budget)
      await_fact "SELECT EXISTS(SELECT FROM decision_round WHERE snapshot::text LIKE '%\"blocked\": \"budget\"%')
        AND (SELECT count(*) FROM task WHERE state='ACCEPTED')=2 AND NOT EXISTS(SELECT FROM confirmed_unit)"
      ;;
    stop)
      "${stack[@]}" run --rm -T --no-deps private-study python - <<'PY'
from eureka.private_runtime import Deployment
from eureka.dare.domain.authority import Denial
from eureka.dare.postgres import PostgresAuthority
d=Deployment.load()
op=PostgresAuthority(d.connections.pg)
ctx=d.config.context("manager","stop synthetic study")
fact=op.begin_denial(ctx,Denial.PAUSE,ctx.project)
op.confirm_denial(fact,d.ledger.append_and_verify(fact))
PY
      before=$(snapshot)
      "${stack[@]}" up -d --no-deps private-study
      await_fact "SELECT EXISTS(SELECT FROM project WHERE state='paused' AND generation>0)
        AND EXISTS(SELECT FROM decision_scan_progress WHERE failures>0 AND last_error='stale_generation')
        AND NOT EXISTS(SELECT FROM run) AND NOT EXISTS(SELECT FROM reservation)"
      for _ in {1..15}; do
        if "${stack[@]}" logs private-study | grep -F 'study_scan_paused reason=stale_generation'; then break; fi
        sleep 1
      done
      "${stack[@]}" logs private-study | grep -F 'study_scan_paused reason=stale_generation'
      [[ $(snapshot) == "$before" ]]
      "${stack[@]}" stop private-study recovery worker
      "${stack[@]}" exec -T postgres sh -ec 'pg_restore --clean --if-exists --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB" /tmp/study-before-pause.dump'
      await_fact "SELECT EXISTS(SELECT FROM project WHERE state='open')
        AND EXISTS(SELECT FROM research_permit WHERE state='ISSUED') AND NOT EXISTS(SELECT FROM run)"
      before=$(snapshot)
      if diagnosis=$("${stack[@]}" run --rm -T --no-deps private-study python -m eureka.private_study check 2>&1); then
        echo 'M2 study accepted a primary behind the denial vault' >&2
        exit 1
      fi
      grep -F 'deny_inventory_mismatch' <<< "$diagnosis"
      "${stack[@]}" up -d --force-recreate --no-deps private-study
      for _ in {1..15}; do
        if "${stack[@]}" logs private-study | grep -F 'study_scan_paused reason=deny_inventory_mismatch'; then break; fi
        sleep 1
      done
      "${stack[@]}" logs private-study | grep -F 'study_scan_paused reason=deny_inventory_mismatch'
      [[ $(snapshot) == "$before" ]]
      ;;
  esac
  if [[ $scenario != stop ]]; then
    metrics=$("${stack[@]}" exec -T private-study python -m eureka.private_study status)
    echo "$metrics"
    analysis_count=$(pg "SELECT count(*) FROM confirmation_analysis WHERE mode='formal'")
    unit_count=$(pg "SELECT count(*) FROM confirmed_unit")
    python3 -c 'import json,sys
m=json.load(sys.stdin)
a,u=map(int,sys.argv[1:])
assert m["formal_analyses"]==a and m["new_independent_units"]==(u if a else None),m' \
      "$analysis_count" "$unit_count" <<< "$metrics"
  fi
  # Scenario oracle and denominators live in the acceptance domain. The runner has no access.
  expected=0
  intervention_restarts=0
  if [[ $scenario == normal ]]; then expected=2; intervention_restarts=1; fi
  if [[ $scenario == budget ]]; then expected=1; fi
  derived=$(pg "SELECT count(DISTINCT t.id) FROM task t JOIN decision_task dt ON dt.task_id=t.id
    JOIN research_intent i ON i.id=dt.intent_id JOIN research_proposal p ON p.id=i.proposal_id
    JOIN domain_event e ON e.id=p.received JOIN event_followup f ON f.event_id=e.causation_id
    JOIN domain_event cause ON cause.id=f.event_id WHERE t.state='ACCEPTED'
    AND cause.event_type='Artifact.Validated' AND f.consumer='Research'
    AND p.actor_id=e.actor_ref")
  [[ $derived == "$expected" ]]
  traced=$(pg "SELECT count(DISTINCT t.id) FROM task t JOIN run r ON r.task_id=t.id
    JOIN research_permit p ON p.id=r.permit_id AND p.consumed_run=r.id
    JOIN decision_round d ON d.id=p.decision_ref JOIN research_intent i ON i.id=p.intent_ref
    JOIN research_proposal proposal ON proposal.id=i.proposal_id
    JOIN task_validation v ON v.run_id=r.id AND v.passed
    JOIN source_edge edge ON edge.input_id=(proposal.source_versions->0->>'id')::uuid
    JOIN artifact_version a ON a.id=edge.output_id AND a.producer_run=r.id
    JOIN artifact_version src ON src.id=edge.input_id AND src.object_version=proposal.source_versions->0->>'version'
      AND src.sha256=proposal.source_versions->0->>'sha256'
    JOIN budget_ledger l ON l.run_id=r.id WHERE t.state='ACCEPTED'")
  total=$(pg "SELECT count(*) FROM task WHERE state='ACCEPTED'")
  [[ $traced == "$total" ]]
  upgrades=$(pg "SELECT count(*) FROM evidence_judgment WHERE assessment='supports'")
  [[ $upgrades == 0 ]]
  echo "M2 scenario=$scenario automatic_followups=$derived/$expected traced_completed_tasks=$traced/$total false_upgrade_scenarios=$upgrades/1 manual_next_task=0 harness_restarts=$intervention_restarts"
  if [[ $scenario == normal || $scenario == missing || $scenario == budget ]]; then
    export ARP_PORT=28453 ARP_OBJECTS_PORT=28454 WEB_PORT=23001
    if [[ -z $web_image ]]; then
      "${stack[@]}" build web
      web_image="eureka-m2-$scenario-$suffix-web:dev"
    elif [[ $web_image != "eureka-m2-$scenario-$suffix-web:dev" ]]; then
      docker image tag "$web_image" "eureka-m2-$scenario-$suffix-web:dev"
    fi
    "${stack[@]}" up -d --wait --wait-timeout 120 --no-build --no-deps api private-workspace web
    {
      "${stack[@]}" exec -T api python -m eureka.private_runtime browser-code
      if [[ $scenario == normal ]]; then
        pg "SELECT jsonb_build_object('ref',r.id,'project',r.project_id,'strategy',r.strategy_id,
          'revision',p.revision,'snapshot',r.snapshot,'result',r.result)
          FROM decision_round r JOIN decision_policy p
          ON (p.project_id,p.id)=(r.project_id,r.strategy_id)"
      fi
    } |
      PYTHONPATH=src EUREKA_WEB_ORIGIN="http://127.0.0.1:$WEB_PORT" ARP_ORIGIN="https://127.0.0.1:$ARP_PORT" \
        python3 tools/check_studio.py "$scenario"
    [[ $(pg "SELECT count(*) FROM publication_release") == 0 ]]
    if [[ $scenario == normal ]]; then
      [[ $(pg "SELECT count(*) FROM publication_review") == 1 ]]
      [[ $(pg "SELECT count(*) FROM knowledge_revision k JOIN claim_receipt r
        ON (r.project_id,r.result_id,r.event_id)=(k.project_id,k.revision_id,k.event_id)
        WHERE k.visibility='restricted' AND k.rev=1") == 2 ]]
      before=$(snapshot)
      revision=$(pg "SELECT revision_id FROM knowledge_revision WHERE scope='private paired counter / counterexample'")
      reuse=("${stack[@]}" exec -T private-study python -m eureka.private_study reuse --knowledge "$revision")
      result=$("${reuse[@]}")
      [[ $("${reuse[@]}") == "$result" && $(snapshot) == "$before" ]]
      echo "M6 reused $result"
      if [[ ${4:-} == --browser ]]; then
        echo "Studio at http://127.0.0.1:$WEB_PORT/studio/knowledge (Compose project eureka-m2-$scenario-$suffix); press Enter to exercise withdrawal and revocation."
        read -r
      fi
      "${stack[@]}" exec -T api python - "$revision" < tools/check_failure_knowledge.py
      if [[ ${4:-} == --browser ]]; then
        echo "Reader revoked; press Enter after checking that Studio clears its session."
        read -r
      fi
      if denied=$("${reuse[@]}" 2>&1); then exit 1; fi
      grep -F 'knowledge_unavailable' <<< "$denied"
      [[ $(snapshot) == "$before" ]]
      pg "SELECT k.revision_id,k.scope,r.command_id,r.event_id FROM knowledge_revision k
        JOIN claim_receipt r ON (r.project_id,r.result_id,r.event_id)=(k.project_id,k.revision_id,k.event_id)
        ORDER BY k.scope"
    fi
  fi
  trap - EXIT
  cleanup
done
