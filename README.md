# dotfiles 🚀

## Project Status

Welcome to our project! Here's the current status of our workflows:

| Workflow | Status |
|----------|--------|
| **Guard Main Branch** | [![Guard Main](https://github.com/ec-intl/workflow-templates/actions/workflows/guard.yml/badge.svg)](https://github.com/ec-intl/workflow-templates/actions/workflows/guard.yml) |
| **Lint Codebase** | [![Lint Codebase](https://github.com/ec-intl/workflow-templates/actions/workflows/super-linter.yml/badge.svg)](https://github.com/ec-intl/workflow-templates/actions/workflows/super-linter.yml) |

## About

This repository contains ECI's dotfiles 🟢, configuration files 📁 for the Company's various tools and applications. We use dotfiles to keep our environment consistent across machines 💻 and codespaces.

The dotfiles in this repository work on both Linux 🐧 and macOS 🍎. For Linux, we use Ubuntu 🐧 with the Bash shell. For macOS, we use the Zsh shell with Oh My Zsh.

The src directory contains standardized aliases, functions, and other scripts that the dotfiles use. The install script updates your `.bashrc` or `.zshrc` file to source the files in the src directories. After installing, you can use the aliases and functions in your terminal.

The bin direcotry contains scripts that you can run from the command-line. The install script adds the bin directory to your PATH so that you can run the scripts from anywhere. See installation steps below.

## Installation

To install the dotfiles, clone this repository to your 🏠 📂 and then 🏃 the following commands:

1. Clone the repository on your local machine:

    ```bash
        git clone git@github.com:ec-intl/dotfiles.git
    ```

2. Navigate to the dotfiles directory:

    ```bash
        cd dotfiles
    ```

3. Run the install.sh script stating the shell you are using, for example, if you are using bash:

    ```bash
        ./install bash
    ```

4. Finally, source your shell's configuration file, for example, if you are using bash:

    ```bash
        source ~/.bashrc
    ```

Once you complete the installation steps, you will see a welcome message 📜.

## Git shortcuts

Run `gpb <new-branch>` in any checkout that tracks a production branch.
For example, `gpb config/uk-squid` runs these three commands in order,
stopping if one fails:

```bash
git switch production
git pull --ff-only
git switch -c config/uk-squid
```

Supply the full branch name. For example, `gpb fix/login` creates
`fix/login`. The function is loaded alongside `gacp`.

## Container task interface

Use `dcpu <task>` to perform a task and `dcpub <task>` to build and perform it.
Existing Compose profiles, such as `dcpu production` and `dcpub ci-testing`,
retain their behavior when no repository task is registered.

On a Mac using the standard local Docker Desktop engine and Python 3,
both commands remove unreferenced images older than six hours before and
after a task, including on failure. They keep backups, deployment and
rollback images, ambiguous service images and images with multiple tags.
Inventory and explicit cleanup tasks run without these hooks.

To opt a disposable `ci-testing` or `ci-linting` service into cleanup, add
the Compose label `com.ec-intl.run: "${ECI_COMPOSE_RUN_ID:-}"`. Only new,
exited containers from this invocation with no mounts, restart policy or
filesystem changes qualify. Logs go to `~/.local/state/dotfiles/compose/`.
The helpers leave volumes, shared build cache and running workloads intact.

A repository can list task names, one per line, in `.eci/compose-tasks` and
provide an executable `.eci/compose-task` handler. The helpers call that handler
with the operation (`up`, `up-build`, `up-detached`, `build`, or `down`) and task
name, and return its exit status. The handler owns the Compose files, local
isolation, interactive input, cleanup and failure reporting for its tasks.
Only files in the current directory are consulted; no shell configuration is
installed or sourced by dispatch. Treat task handlers as executable repository
code, just like its existing build and container scripts.

For example, ecisite provides `dcpu preview`, `dcpu preview-assets` and
`dcpu preview-checks`. Use that repository's README for its supported tasks.
After the approved dotfiles change is published, update the installed dotfiles
before using repository tasks. This addition does not install itself.

## Uninstallation

To uninstall the dotfiles, run the following commands:

1. Navigate to the dotfiles directory:

    ```bash
        cd dotfiles
    ```

2. Run the uninstall.sh script stating the shell you are using, for example, if you are using bash:

    ```bash
        ./uninstall bash
    ```

The uninstall script will remove the dotfiles from your home directory and restore your shell's configuration file to its original state.

## Getting the latest version

To get the latest version of the dotfiles, run the following commands:

1. Navigate to the dotfiles directory:

    ```bash
        cd dotfiles
    ```

2. Run the update.sh script stating the shell you are using, for example, if you are using bash:

    ```bash
        ./update bash
    ```

The update script will pull the latest version of the dotfiles from the remote repository and update your shell's configuration file to source the files in the src directories.

## Customization

If you want to customize the dotfiles, edit the files in the dotfiles directory and rerun your shell's configuration file. You can add your own aliases, `.env` files, and functions to corresponding files in the `$HOME/bash-src` or `$HOME/zsh-src` directories. The install script will automatically source these files when you run it.

## Contents

Here is the dotfiles's directory structure (note that Zsh uses the bash functions file):

### Dotfiles Directory Structure

```plaintext
|--- src
    |--- bash
        |--- aliases
        |--- functions
        |--- env.env
    |--- zsh
        |--- aliases
        |--- env.env
|--- bin
    |--- gres: This script replaces a pattern in a file, but does not change the file's contents.
|--- install
|--- License
|--- README.md
|--- run-linter
|--- uninstall
|--- update
```

## Further Information

You can find more information about each dot file in this repository by reading the comments in the files themselves.

## Troubleshooting

If you have any problems with the dotfiles, please open an issue in this repository.

## Site startup

The installed `start-server <repository> [branch]` command preserves the existing
startup sequence: prepare Docker access, prune unused resources to reclaim disk
space, use the configured ECR credential helper to pull the application and ECI proxy images, update the
checkout, and launch through the shared Compose interface. Staging runs in the
foreground; other branches run detached. Failures stop startup and retain the
pull reports in `~/deployments`; successful completion removes that directory.

The branch defaults to `production` for all three commands:

```bash
start-server ecisite
stop-server ecisite
restart-server ecisite
```

Pass a branch explicitly when needed, for example `start-server ecisite staging`.
`stop-server` calls the shared Compose `down` task without pulling or pruning.
`restart-server` stops first and starts only if stopping succeeds.

After updating an existing installation, open a new terminal or load the shared
helpers with `source "$HOME/dotfiles/src/bash/functions"`. This adds the installed
commands to PATH without duplicating that entry. Check availability with
`command -v start-server stop-server restart-server`.

For example, `start-server ecisite production` updates and starts the production
checkout. Within an updated ecisite checkout, `dcpu production` uses the same
image preparation. Its approved content migration is owned by ecisite, runs once,
and preserves subsequent administration edits. The older instance-maker
`start-server.sh` is a deprecated forwarding wrapper.

Use `dcpu ci-testing` and `dcpu ci-linting` for local container checks. Tests replace
server commands with isolated fixtures; they never prune the host or contact AWS.

### Service-owned image preparation

For a named service, host bootstrap creates the directory
`~/.config/eci/services/<repository>`. Inspect the checkout’s
`.eci/compose-tasks` and executable `.eci/compose-task` before registration.
After updating the selected branch, `start-server` invokes the registered task
as `prepare <branch>` and starts it only on success. The task owns image pulls.
Existing sites without this registration continue their usual preparation.

From a clean checkout, `config-server <name>` fast-forwards local production
from origin and creates `config/<name>` there. For an existing configuration
branch use `git switch config/<name>`. Registered tasks invoked through
`dcpu` or `dcpub` receive any arguments after the task name verbatim.

## Local operator service

After deployment, start one foreground listener from any directory.

```sh
dcpu operator start
```

Keep this shell open. Startup takes no job arguments and never submits or
resumes work. Ctrl-C stops the listener. A stopped listener does not cancel
a remote job. The application's deadline and independent cleanup still apply.

From a separate, provisioned client session use
`dcpu operator VERB IDENTITY APPLICATION JOB`. Choose `check` for a preview,
`submit` for a new authorized job, `status` to inspect it, `result` for
permitted files and `recover` only after reconciliation. A successful submit
means the provider accepted the request locally. Check status before taking
further action. Recovery keeps the original claim, UUID, digest and deadline.
Never remove a claim to clear an error. File retrieval verifies SHA-256
before returning the new local directory.

### Deployment contract

Install the production distribution with Bash or Zsh, system Python 3.9+
and OpenSSH with Ed25519 signing support. The service owner controls
`~/.eci-operator` (0700) and its private files (0600). Use separate OS
accounts for mutually untrusted clients. Sessions sharing a UID share that
account's filesystem access.

Provision client accounts once with the service owner's numeric UID in
`~/.eci-operator/host.uid` and a signing identity at `~/.ssh/eci-IDENTITY`.
Keep private keys on the client. Use a public key file backed by the client's
SSH agent for a protected signing key. The service verifies one signature per
connection against a fresh challenge and the complete request. It never
accepts a client program, shell command, file path or environment.

Provision the service with the reviewed application package and private
`policy.json`. Under `operators`, each identity needs its `key` (Ed25519
public key without a comment), `expires` (Unix seconds) and `apps` mapping
application names to allowed verbs. Under `providers`, each application
needs the SHA-256 in `sha256`, an optional list of environment names in
`environment` and `format` set to `zipapp` for an APPLICATION.pyz package.
The default provider uses APPLICATION.py. Install both policy and provider
directly in the private directory. Reject unknown grants by omission.

Providers receive the operation, identity, job and JSON claim. Enforce job
access on every invocation. Return only JSON safe for that caller.
For authorize-submit and authorize-recover return positive integer `minutes`
and a 64-character lowercase SHA-256 `digest`. Recheck the same plan before
effects. A provider must never create fresh work during recovery. Keep
result files beneath APPLICATION/runs/UUID. Return an `artifacts` mapping of
allowed basenames to SHA-256 digests. Use application approval records to
authorize subsequent jobs without changing the listener or client keys.

### Reviewing a new provider

Follow one request through `Operator.handle` in `src/bash/operator_service.py`.
`SignedRequest` checks the grant and signature. `Provider` pins the code and
passes only the approved environment. The host reserves `HOME` and `PATH`.
`Job.dispatch` handles queries before the write path. `JobRegistry` owns
live workers for one listener, while `Job.reserve` persists the claim across
restarts. `Artifacts` checks the delivery before the client exposes it.

Use `tests/test_operator.py` to exercise these boundaries with a fixture
provider. Adding an application requires its own package and policy entry.
Keep application-specific verbs and approval rules inside the provider.
