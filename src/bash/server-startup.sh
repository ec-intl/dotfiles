#!/usr/bin/env bash
# Shared implementation of the established website startup sequence.

_eci_prepare_server_images() (
  set -euo pipefail
  repository="$1"
  branch="$2"
  registry="${AWSECR:-${aws_ecr:-185299487714.dkr.ecr.us-east-2.amazonaws.com}}"
  reports="$HOME/deployments"
  mkdir -p "$reports" || exit "$?"
  echo 'Preparing Docker access and reclaiming unused space...'
  sudo chmod 666 /var/run/docker.sock || exit "$?"
  docker system prune -af || exit "$?"
  echo "Pulling $repository:$branch and ECI proxy images..."
  # Keep the established image list. Each report retains its own output.
  for image in "$repository:$branch" ecisite:dante-proxy ecisite:squid-proxy; do
    report="$reports/out.${image//[:\/]/_}"
    if docker pull "$registry/$image" >"$report" 2>&1; then
      cat "$report"
    else
      pull_status="$?"
      cat "$report" >&2
      exit "$pull_status"
    fi
  done
)

_eci_validate_server_arguments() {
  local command="$1"
  shift
  if [[ $# -lt 1 || $# -gt 2 || ! "$1" =~ ^[a-zA-Z0-9_.-]+$ || "$1" == .* || "$1" == -* ||
        ! "${2-production}" =~ ^[a-zA-Z0-9_.-]+$ || "${2-production}" == .* || "${2-production}" == -* ]]; then
    echo "Usage: $command <repository> [branch] (default: production)" >&2
    return 2
  fi
}

_eci_check_server_task() {
  if [[ ! -x .eci/compose-task ]] || ! grep -Fxq -- "$1" .eci/compose-tasks; then
    echo "Registered service requires an executable .eci/compose-task and listed task: $1" >&2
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
  if [[ ! -d "$registration" ]]; then
    _eci_prepare_server_images "$repository" "$branch"
  fi
  echo "Updating $repository checkout to $branch..."
  cd "$HOME/$repository"
  git checkout "$branch"
  git pull
  echo "Starting $repository ($branch)..."
  # Ask the registered service to prepare its images before starting it.
  if [[ -d "$registration" ]]; then
    unset ECI_SERVER_IMAGES_READY
    _eci_check_server_task "$branch"
    _eci_server_operation prepare "$branch"
  else
    export ECI_SERVER_IMAGES_READY="$repository:$branch"
  fi
  if [[ "$branch" == staging ]]; then
    _eci_server_operation up "$branch"
  else
    _eci_server_operation up-detached "$branch"
  fi
  if [[ ! -d "$registration" ]]; then
    rm -rf "$HOME/deployments/"
  fi
  echo 'Server started successfully.'
)

_eci_stop_server() (
  set -eo pipefail
  _eci_validate_server_arguments stop-server "$@" || exit "$?"
  repository="$1"
  branch="${2-production}"
  cd "$HOME/$repository" || exit "$?"
  echo "Stopping $repository ($branch)..."
  if [[ -d "$HOME/.config/eci/services/$repository" ]]; then
    _eci_check_server_task "$branch" || exit "$?"
  fi
  _eci_server_operation down "$branch" || exit "$?"
  echo 'Server stopped successfully.'
)

_eci_restart_server() (
  set -eo pipefail
  _eci_validate_server_arguments restart-server "$@" || exit "$?"
  _eci_stop_server "$@" || exit "$?"
  _eci_start_server "$@"
)
