#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:-}" in
  all) groups=(compose python web contracts) ;;
  compose|python|web|contracts) groups=("$1") ;;
  *) echo "Usage: bash tools/verify_local.sh {compose|python|web|contracts|all}" >&2; exit 2 ;;
esac
[[ $# == 1 ]] || exit 2

mkdir -p .local/verification
evidence=$(mktemp -d "$PWD/.local/verification/run.XXXXXXXX")
echo "Verification logs: $evidence"
{
  git rev-parse HEAD
  if [[ -n $(git status --porcelain) ]]; then echo "worktree=dirty"; else echo "worktree=clean"; fi
  uname -srmo
  date -u +%FT%TZ
} | tee "$evidence/revision"

run() {
  printf '+'
  printf ' %q' "$@"
  printf '\n'
  "$@"
}

verify() {
  case "$1" in
    compose)
      run docker version --format '{{.Client.Version}} / {{.Server.Version}}'
      run docker compose version
      mkdir "$evidence/compose"
      EUREKA_COMPOSE_LOG_DIR="$evidence/compose" bash tools/check_compose.sh ;;
    python)
      [[ $(uv --version | cut -d' ' -f2) == 0.13.13 ]]
      run uv --version
      run uv sync --locked --managed-python --group integration
      run uv run --no-sync python --version
      run uv run --no-sync ruff format --check .
      run uv run --no-sync ruff check .
      run uv run --no-sync mypy
      run uv run --no-sync pytest -v tests/unit
      run uv run --no-sync pytest -v tests/architecture
      run uv build --wheel --sdist ;;
    web)
      run node --version
      run npm --version
      [[ $(node --version) == "v$(cat .node-version)" ]]
      cd apps/web
      [[ "npm@$(npm --version)" == "$(node -p 'require("./package.json").packageManager')" ]]
      run npm ci
      run npm run format:check
      run npm run lint
      run npm run typecheck
      run npm run build
      run npm test ;;
    contracts)
      run uv --version
      [[ $(uv --version | cut -d' ' -f2) == 0.13.13 ]]
      run uv python install "$(cat .python-version)"
      local interpreter
      interpreter=$(uv python find --managed-python "$(cat .python-version)")
      run "$interpreter" -m venv .local/contracts-venv
      run .local/contracts-venv/bin/python --version
      run .local/contracts-venv/bin/python -m pip install -r tools/requirements-contracts.txt
      run .local/contracts-venv/bin/python tools/check_contracts.py ;;
  esac
}

result=0
for group in "${groups[@]}"; do
  # A failed command stops its group. Run remaining independent groups for the report.
  set +e
  (set -e; verify "$group") 2>&1 | tee "$evidence/$group.log"
  codes=("${PIPESTATUS[@]}")
  set -e
  printf '%s exit=%s log_exit=%s\n' "$group" "${codes[@]}" | tee -a "$evidence/status"
  if (( codes[0] || codes[1] )); then result=1; fi
done
exit "$result"
