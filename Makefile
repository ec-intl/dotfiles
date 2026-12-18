# The shell wrappers select fixed targets. Read arguments as quoted shell data.
.PHONY: help check-operator operator-start operator-client server-task before after ci-testing ci-linting

help:
	@printf '%s\n' 'Use eci-operator start or eci-operator VERB IDENTITY APPLICATION JOB.'

check-operator:
	@test -r "$$HOME/.local/share/dotfiles/site/operator_service.py" || \
	  bash -c '. "$$HOME/dotfiles/src/bash/functions"; emsg C_INSTALL >&2; exit 1'

operator-start: check-operator
	@if [ "$$ECI_OPERATOR_STDERR" = 3 ]; then exec 2>&3 3>&-; fi; \
	  exec "$$HOME/.local/share/dcpu/operator/bin/python" -I "$$HOME/.local/share/dotfiles/site/operator_service.py" start

operator-client: check-operator
	@if [ "$$ECI_OPERATOR_STDERR" = 3 ]; then exec 2>&3 3>&-; fi; \
	  exec "$$HOME/.local/share/dcpu/operator/bin/python" -I "$$HOME/.local/share/dotfiles/site/operator_service.py" "$$ECI_VERB" "$$ECI_ACTOR" "$$ECI_APP" "$$ECI_JOB"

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
