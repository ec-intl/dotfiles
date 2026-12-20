# The shell wrappers select fixed targets. Read arguments as quoted shell data.
.PHONY: help server-task before after ci-testing ci-linting

help:
	@printf '%s\n' 'Run dcpu PROFILE from a Docker Compose project.'

# Run service-owned operations only from the explicit server commands.
server-task:
	@exec ./.eci/compose-task "$$ECI_OPERATION" "$$ECI_BRANCH"

before:
	@exec python3 -I "$$HOME/dotfiles/src/bash/compose_cleanup.py" before

after:
	@exec python3 -I "$$HOME/dotfiles/src/bash/compose_cleanup.py" after "$$ECI_SNAPSHOT"

# The development checkout contains the test harness and its container definitions.
ci-testing ci-linting:
	@exec ./.eci/compose-task up "$@"
