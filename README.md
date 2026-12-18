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

## Compose profiles and host tasks

Use `dcpu PROFILE` for `docker compose --profile PROFILE up`. Use
`dcpub PROFILE` to build first. The helpers accept exactly one profile.
They ignore repository task registrations and reject extra arguments.

Use the repository's Makefile for host work and multi-step workflows.
Run `make` in this checkout to see the available commands.

On a Mac using the standard local Docker Desktop engine and Python 3,
both commands remove unreferenced images older than six hours before and
after a task, including on failure. They keep backups, deployment and
rollback images, ambiguous service images and images with multiple tags.
The installed Makefile runs the cleanup hooks.

For `ci-testing`, `ci-linting` and `ci-docs`, the helpers read Compose's
file selection, including `COMPOSE_FILE` in `.env`. They add a temporary
run label to the matching service only if the rest of the resolved
configuration stays the same. Run the command from the Compose project
directory. Cleanup skips containers from other working directories.

These managed runs use `up --no-recreate` to protect existing containers
and their writable files. Even when `dcpub` builds a new image, Compose
reuses existing containers, including dependencies, with their previous
configuration.

Only new, exited containers from this invocation with no mounts, restart
policy or filesystem changes qualify. Logs go to `~/.local/state/dotfiles/compose/`.
The helpers leave volumes, shared build cache and running workloads intact.

## Local tests

Run `make ci-testing` from the development checkout with a local Docker
engine. The first build downloads the shell tools and the Python wheels
listed in `src/bash/requirements.txt`. Docker reuses the build cache on
subsequent runs. The tests run without network access and mount the
checkout read-only. GitHub runs the same target.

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
checkout. Use the server commands for image preparation and site migrations. The older instance-maker
`start-server.sh` is a deprecated forwarding wrapper.

In the development checkout, use `make ci-testing` and `make ci-linting`. Tests replace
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
branch use `git switch config/<name>`.

## Local operator service

Open a new shell after upgrading. The `eci-operator` command calls the
installed Makefile from any directory. Use `dcpu operator` only for a
Compose profile named `operator`.

**Host** — Start the listener once from any directory. Keep the terminal open.

```sh
eci-operator start
```

Startup launches no jobs. Ctrl-C stops the listener. Remote jobs continue
until completion or their original deadline.

**Operator** — From a separate authorized session, run
`eci-operator VERB IDENTITY APPLICATION JOB`. Reuse the listener for later jobs.

| Verb | When to use it |
| --- | --- |
| `check` | Preview the job without launching it. |
| `submit` | Submit an approved job once. Check status to confirm startup. |
| `status` | Check progress, especially after a timeout. |
| `result` | Download permitted files and verify their SHA-256 hashes. |
| `recover` | Resume a reconciled job with its original UUID, digest and deadline. |

Never delete a claim or resubmit an uncertain job.

[Operator setup and provider requirements](src/bash/operator.md)
