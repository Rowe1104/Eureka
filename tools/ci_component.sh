#!/usr/bin/env bash
# Each GitHub matrix job owns a fresh, disposable synthetic stack.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
stage=${1:?component required}
case "$stage" in
  l1-*) targets=(--group "${stage#l1-}") ;;
  l3-scientific-validation) targets=(tests/integration/test_synthetic_acceptance.py) ;;
  *) echo "Unknown CI component: $stage" >&2; exit 2 ;;
esac
project="eureka-ci-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-$(python3 -c 'import secrets; print(secrets.token_hex(5))')"
stack=(docker compose --env-file .env.test.example -p "$project" -f compose.yaml)
out=${EUREKA_CI_DIAGNOSTICS:?set private diagnostics directory}
mkdir -p "$out/suite"
# verify runs as UID 65532. The runner retains ownership of its evidence directory.
sudo chown 65532 "$out/suite"
cleanup() {
  local status=$?
  trap - EXIT
  set +e
  bash tools/ci_stack_evidence.sh "$out" "$project" .env.test.example
  local evidence_status=$?
  "${stack[@]}" --profile verify down --volumes --remove-orphans
  local down_status=$?
  printf '{"test_exit":%s,"evidence_exit":%s,"cleanup_exit":%s}\n' "$status" "$evidence_status" "$down_status" > "$out/cleanup.json"
  if (( status != 0 )); then exit "$status"; fi
  if (( evidence_status != 0 )); then exit "$evidence_status"; fi
  exit "$down_status"
}
trap cleanup EXIT
"${stack[@]}" build verify
"${stack[@]}" --profile verify up -d --wait postgres objects deny-vault restore-objects
"${stack[@]}" run --rm --no-deps verify alembic upgrade head
"${stack[@]}" run --rm --no-deps -v "$out/suite:/evidence" verify python tools/run_integration.py --diagnostics-dir /evidence "${targets[@]}"
