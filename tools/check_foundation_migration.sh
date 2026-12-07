#!/usr/bin/env bash
# Exercise a disposable PG/S3 installation without publishing a host port.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source tools/ci_compose_resources.sh
umask 077
state=$(mktemp -d)
nonce=$(python3 -c 'import secrets; print(secrets.token_hex(6))')
project="eureka-wp01-migration-$nonce"
require_fresh_project "$project"
stack=(docker compose -p "$project" --env-file "$state/env" -f compose.yaml -f compose.private.yaml)
cleanup() {
    local rc=$? reservation
    trap - EXIT
    if [[ -e "$state/env" ]]; then
        dispose_project "$project" "${stack[@]}" || rc=1
    fi
    for reservation in $(docker volume ls -q --filter "label=eureka.preview.ipam-owner=$project"); do
        docker volume rm "$reservation" >/dev/null || rc=1
    done
    rm -f "$state/env" "$state/compose.networks.json"
    rmdir "$state"
    exit "$rc"
}
trap cleanup EXIT
{
    printf 'POSTGRES_DB=wp01_drill_%s\nPOSTGRES_USER=wp01_%s\n' "$nonce" "$nonce"
    for key in POSTGRES_PASSWORD RECOVERY_PASSWORD EVENT_WORKER_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY MATERIAL_ACCESS_KEY MATERIAL_SECRET_KEY TEST_VAULT_PASSWORD; do
        printf '%s=%s\n' "$key" "$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
    done
} > "$state/env"
PYTHONPATH=tools python3 -c 'from pathlib import Path; import sys; from private_preview import configure_networks; configure_networks(Path(sys.argv[1]), sys.argv[2])' "$state" "$project"
if [[ -f "$state/compose.networks.json" ]]; then stack+=(-f "$state/compose.networks.json"); fi
echo "migration_drill_project=$project"
"${stack[@]}" build private-bootstrap
"${stack[@]}" up -d --no-build --wait postgres objects deny-vault
"${stack[@]}" run --rm --no-deps material-buckets
"${stack[@]}" run --rm --no-deps -v "$PWD/tools/check_foundation_migration.py:/tmp/wp01-migrate.py:ro" private-bootstrap python /tmp/wp01-migrate.py
