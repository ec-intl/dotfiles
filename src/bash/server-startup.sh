#!/usr/bin/env bash
# Shared implementation of the established website startup sequence.

# Pull the application and existing proxy images. Keep failed pull reports.
_eci_prepare_server_images() {
  local repository="$1" branch="$2" registry images image report pull_status
  # 1. Verify access before pulling and use the repository's declared registry.
  docker info >/dev/null || return "$?"
  registry="${AWSECR:-${aws_ecr:-}}"
  if [[ -z "$registry" ]]; then
    images=$(docker compose --profile "$branch" config --images) || return "$?"
    while IFS= read -r image; do
      if [[ "$image" == */"$repository:$branch" ]]; then
        registry="${image%/*}"
        break
      fi
    done <<< "$images"
  fi
  if [[ -z "$registry" ]]; then
    emsg "Set AWSECR or declare a registry for $repository:$branch in Compose." >&2
    return 2
  fi
  mkdir -p "$HOME/deployments" || return "$?"
  imsg "Pulling $repository:$branch and proxy images..."
  # 2. Reserve a report for each pull so concurrent runs keep separate files.
  for image in "$repository:$branch" ecisite:dante-proxy ecisite:squid-proxy; do
    report=$(mktemp "$HOME/deployments/out.${image//[:\/]/_}.XXXXXXXX") || return "$?"
    _eci_pull_reports+=("$report")
    if docker pull "$registry/$image" >"$report" 2>&1; then
      cat "$report" || return "$?"
    else
      pull_status="$?"
      cat "$report" >&2
      return "$pull_status"
    fi
  done
}

_eci_validate_server_arguments() {
  local command="$1"
  shift
  if [[ $# -lt 1 || $# -gt 2 || ! "$1" =~ ^[a-zA-Z0-9_.-]+$ || "$1" == .* || "$1" == -* ||
        ! "${2-production}" =~ ^[a-zA-Z0-9_.-]+$ || "${2-production}" == .* || "${2-production}" == -* ]]; then
    emsg "Usage: $command <repository> [branch] (default: production)" >&2
    return 2
  fi
}

# Run an operation for a registered branch and return the handler's status.
_eci_server_task() {
  # 1. Require the checkout to list the branch and supply an executable handler.
  if [[ ! -x .eci/compose-task ]] || ! grep -Fxq -- "$2" .eci/compose-tasks; then
    emsg "Registered service requires an executable .eci/compose-task and listed task: $2" >&2
    return 1
  fi
  # 2. Pass the operation and branch to the installed server-task target.
  ECI_OPERATION="$1" ECI_BRANCH="$2" _eci_make server-task
}

# Update the requested branch and start its service unless preparation fails.
_eci_start_server() (
  set -eo pipefail
  _eci_validate_server_arguments start-server "$@" || exit "$?"
  repository="$1"
  branch="${2-production}"
  local dispatch=_eci_compose
  # 1. Switch branches before pulling so Git cannot restore a same-named file.
  local -a _eci_pull_reports=()
  imsg "Updating $repository checkout to $branch..."
  cd "$HOME/$repository" || exit "$?"
  git switch "$branch" || exit "$?"
  git pull || exit "$?"
  imsg "Starting $repository ($branch)..."
  # 2. Use the same service registration for preparation and startup.
  if [[ -d "$HOME/.config/eci/services/$repository" ]]; then
    dispatch=_eci_server_task
    unset ECI_SERVER_IMAGES_READY
    "$dispatch" prepare "$branch" || exit "$?"
  else
    _eci_prepare_server_images "$repository" "$branch" || exit "$?"
    export ECI_SERVER_IMAGES_READY="$repository:$branch"
  fi
  if [[ "$branch" == staging ]]; then
    "$dispatch" up "$branch" || exit "$?"
  else
    "$dispatch" up-detached "$branch" || exit "$?"
  fi
  # 3. Keep reports on failure. Remove only the paths this run reserved.
  if (( ${#_eci_pull_reports[@]} )); then
    rm -f -- "${_eci_pull_reports[@]}" || exit "$?"
  fi
  kmsg 'Server started successfully.'
)

# Stop the requested service and propagate a failed shutdown to restart.
_eci_stop_server() (
  set -eo pipefail
  _eci_validate_server_arguments stop-server "$@" || exit "$?"
  repository="$1"
  branch="${2-production}"
  cd "$HOME/$repository" || exit "$?"
  imsg "Stopping $repository ($branch)..."
  # 1. Ignore checkout tasks unless the user registered this service.
  if [[ -d "$HOME/.config/eci/services/$repository" ]]; then
    _eci_server_task down "$branch" || exit "$?"
  else
    _eci_compose down "$branch" || exit "$?"
  fi
  kmsg 'Server stopped successfully.'
)

_eci_restart_server() (
  set -eo pipefail
  _eci_validate_server_arguments restart-server "$@" || exit "$?"
  _eci_stop_server "$@" || exit "$?"
  _eci_start_server "$@"
)
