# Only destroy Compose resources of a project that was empty before the drill.
require_fresh_project() {
  local project=$1 rows
  rows=$(docker ps -aq --filter "label=com.docker.compose.project=$project") || return 1
  [[ -z $rows ]] || { echo "Project $project already has containers" >&2; return 1; }
  rows=$(docker volume ls -q) || return 1
  if grep -q "^${project}_" <<< "$rows"; then echo "Project $project already has volumes" >&2; return 1; fi
  rows=$(docker network ls --format '{{.Name}}') || return 1
  if grep -q "^${project}_" <<< "$rows"; then echo "Project $project already has networks" >&2; return 1; fi
}

dispose_project() {
  local project=$1
  shift
  "$@" --profile '*' down --volumes --timeout 10 || return 1
  require_fresh_project "$project" || return 1
  echo "Verified project cleanup: $project"
}
