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

For a single service with the same name as its profile, both helpers return
the container’s exit status. The helpers replace Compose’s standalone
abort notice with “Stopping Compose after container exit.” Check the exit
code for success or failure. Service logs retain their original text. If Compose cannot list the services, the helpers
stop before startup. CI profiles, `*` and projects with multiple services
keep their usual Compose behavior.

Use the repository's Makefile for host work and multi-step workflows.
Run `make` in this checkout to see the available commands.

On a Mac using the standard local Docker Desktop engine and Python 3,
both commands remove unreferenced images older than six hours before and
after a task, including on failure. They keep backups, deployment and
rollback images, images with registry digests, images with multiple tags
and named images outside the three CI services below.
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

## Server commands and optional site settings

Dotfiles supplies `start-server <repository> [branch]`, `stop-server` and
`restart-server`. The branch defaults to `production`. If Git cannot switch
to the branch, startup exits before pulling, even if a file shares its name.

Services with a `~/.config/eci/services/<repository>` directory use the
checkout's task handler for preparation, startup and shutdown. Other services
use Compose directly. Start and restart pull the exact Compose image
that matches `<repository>:<branch>`. They use `AWSECR` or
`aws_ecr` only when Compose lists no matching image. A failed Compose lookup
or pull stops startup. The commands pull the Dante and Squid proxies only
when the profile lists them. Your Docker credential helper supplies registry access.

For a detached Compose start, the command prints the application image ID
only if it finds at least one matching container and every matching
container runs that image ID.
If verification fails, check the reported IDs and the pull reports in
`~/deployments`. This check does not test HTTP readiness.

The first interactive Bash or Zsh shell links the optional private ECIHelper
settings from a clean production checkout at `~/pysrc/ECIHelper` or
`~/ECIHelper`. It runs `operations/Makefile` explicitly and leaves existing site
links in place. Later shells refresh the linked checkout through ECIHelper.
The server commands also work on accounts that use dotfiles alone.

Run `./update bash` or `./update zsh` for your shell and open a fresh terminal.
The installer puts the shared formatter in `~/.local/share/dotfiles/venv`
and leaves earlier environments in place.
