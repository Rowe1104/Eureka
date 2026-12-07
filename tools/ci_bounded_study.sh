#!/usr/bin/env bash
set -euo pipefail
out=${EUREKA_CI_DIAGNOSTICS:?set diagnostics directory}
mkdir -p "$out"
umask 077
log=$(mktemp)
trap 'rm -f "$log"' EXIT
start=$(date -u +'%FT%TZ')
rc=0
protocols=(docs/research-protocols/{失败记录可见性,合成提案质量}-1.0.0.md.frozen)
if sha256sum "${protocols[@]}" > "$out/protocols.txt"; then
  bash tools/check_study_compose.sh > "$log" 2>&1 || rc=$?
else
  rc=$?
  echo frozen_protocol_unavailable > "$log"
fi
# Export only enumerated synthetic case names, numerical outcomes and known error classes.
awk '
  /^frozen_protocol_unavailable$/ {print}
  /^M2 study scenario=(normal|null|missing|budget|stop)$/ {print}
  /^M2 scenario=(normal|null|missing|budget|stop) automatic_followups=[0-9]+\/[0-9]+ traced_completed_tasks=[0-9]+\/[0-9]+ false_upgrade_scenarios=[0-9]+\/1 manual_next_task=0 harness_restarts=[0-9]+$/ {print}
  /^M2 missing fact/ {print "condition_timeout"}
  /out of shared memory/ {print "pg_lock_memory_exhausted"}
  /Traceback \(most recent call last\)/ {print "python_exception"}
' "$log" > "$out/scenarios.txt"
printf '{"start":"%s","end":"%s","candidate":"%s","event":"%s","model_budget":0,"exit":%s}\n' "$start" "$(date -u +'%FT%TZ')" "$(git rev-parse HEAD)" "${GITHUB_EVENT_NAME:-local}" "$rc" > "$out/study.json"
cat "$out/scenarios.txt" "$out/study.json"
exit "$rc"
