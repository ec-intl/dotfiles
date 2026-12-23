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

_eci_check_server_task() {
  if [[ ! -x .eci/compose-task ]] || ! grep -Fxq -- "$1" .eci/compose-tasks; then
    emsg "Registered service requires an executable .eci/compose-task and listed task: $1" >&2
    return 1
  fi
}

_eci_server_operation() {
  # 1. Keep registered service handlers separate from generic Compose profiles.
  if [[ -f .eci/compose-tasks ]] && grep -Fxq -- "$2" .eci/compose-tasks; then
    _eci_check_server_task "$2" || return $?
    ECI_OPERATION="$1" ECI_BRANCH="$2" _eci_make server-task
  else
    _eci_compose "$1" "$2"
  fi
}

_eci_start_server() (
  set -eo pipefail
  _eci_validate_server_arguments start-server "$@" || exit "$?"
  repository="$1"
  branch="${2-production}"
  registration="$HOME/.config/eci/services/$repository"
  # 1. Use the selected checkout's Compose configuration for image preparation.
  local -a _eci_pull_reports=()
  imsg "Updating $repository checkout to $branch..."
  cd "$HOME/$repository" || exit "$?"
  git checkout "$branch" || exit "$?"
  git pull || exit "$?"
  imsg "Starting $repository ($branch)..."
  # 2. Delegate image preparation to a registered service, or pull its profile.
  if [[ -d "$registration" ]]; then
    unset ECI_SERVER_IMAGES_READY
    _eci_check_server_task "$branch" || exit "$?"
    _eci_server_operation prepare "$branch" || exit "$?"
  else
    _eci_prepare_server_images "$repository" "$branch" || exit "$?"
    export ECI_SERVER_IMAGES_READY="$repository:$branch"
  fi
  if [[ "$branch" == staging ]]; then
    _eci_server_operation up "$branch" || exit "$?"
  else
    _eci_server_operation up-detached "$branch" || exit "$?"
  fi
  # 3. Keep reports on failure. Remove only the paths this run reserved.
  if (( ${#_eci_pull_reports[@]} )); then
    rm -f -- "${_eci_pull_reports[@]}" || exit "$?"
  fi
  kmsg 'Server started successfully.'
)

_eci_stop_server() (
  set -eo pipefail
  _eci_validate_server_arguments stop-server "$@" || exit "$?"
  repository="$1"
  branch="${2-production}"
  cd "$HOME/$repository" || exit "$?"
  imsg "Stopping $repository ($branch)..."
  if [[ -d "$HOME/.config/eci/services/$repository" ]]; then
    _eci_check_server_task "$branch" || exit "$?"
  fi
  _eci_server_operation down "$branch" || exit "$?"
  kmsg 'Server stopped successfully.'
)

_eci_restart_server() (
  set -eo pipefail
  _eci_validate_server_arguments restart-server "$@" || exit "$?"
  _eci_stop_server "$@" || exit "$?"
  _eci_start_server "$@"
)
