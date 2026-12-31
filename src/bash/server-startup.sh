#!/usr/bin/env bash
# Shared implementation of the established website startup sequence.

# Pull the profile's application and declared proxies. Save the application
# reference in the caller alongside its pull reports. Return the first error.
_eci_prepare_server_images() {
  local repository="$1" branch="$2" registry images image report pull_status
  # 1. Verify Docker access and resolve only images in the requested profile.
  docker info >/dev/null || return "$?"
  # 1.1 Prefer the image Compose will start over a stale shell default.
  images=$(docker compose --profile "$branch" config --images) || return "$?"
  local -a proxies=()
  while IFS= read -r image; do
    case "${image##*/}" in
      "$repository:$branch") application="$image" ;;
      ecisite:dante-proxy|ecisite:squid-proxy) proxies+=("$image") ;;
    esac
  done <<< "$images"
  if [[ -z "$application" ]]; then
    registry="${AWSECR:-${aws_ecr:-}}"
    if [[ -z "$registry" ]]; then
      emsg "Set AWSECR or declare a registry for $repository:$branch in Compose." >&2
      return 2
    fi
    application="$registry/$repository:$branch"
  fi
  mkdir -p "$HOME/deployments" || return "$?"
  imsg "Pulling $application and configured proxies..."
  # 2. Reserve a report for each pull so concurrent runs keep separate files.
  for image in "$application" "${proxies[@]}"; do
    report=$(mktemp "$HOME/deployments/out.${image//[:\/]/_}.XXXXXXXX") || return "$?"
    _eci_pull_reports+=("$report")
    if docker pull "$image" >"$report" 2>&1; then
      cat "$report" || return "$?"
    else
      pull_status="$?"
      cat "$report" >&2
      return "$pull_status"
    fi
  done
}

# Check the detached profile's application against the image captured before up.
# Return nonzero on missing, stopped or stale containers or a Docker error.
_eci_verify_server_image() {
  local profile="$1" reference="$2" expected="$3" ids id details name actual running found=''
  # 1. Match by image reference, since service and container names vary by site.
  ids=$(docker compose --profile "$profile" ps --all --orphans=false -q) || return "$?"
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    details=$(docker container inspect --format '{{.Config.Image}} {{.Image}} {{.State.Running}}' "$id") || return "$?"
    read -r name actual running <<< "$details"
    [[ "$name" == "$reference" ]] || continue
    if [[ "$actual" != "$expected" || "$running" != true ]]; then
      emsg "$reference expected $expected, got $actual (running=$running)." >&2
      return 1
    fi
    found=1
  done <<< "$ids"
  # 2. A running proxy alone cannot confirm that the application started.
  if [[ -z "$found" ]]; then
    emsg "No running container for $reference ($expected)." >&2
    return 1
  fi
  imsg "Verified $reference ($expected)."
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
  local dispatch=_eci_compose application='' expected=''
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
    # 2.1 Capture the pulled ID before Compose can reuse or replace a tag.
    if [[ -n "$application" ]]; then
      expected=$(docker image inspect --format '{{.Id}}' "$application") || exit "$?"
    fi
    "$dispatch" up-detached "$branch" || exit "$?"
    if [[ -n "$application" ]]; then
      _eci_verify_server_image "$branch" "$application" "$expected" || exit "$?"
    fi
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
