"""Verify public installations, server dispatch and optional site initialization."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class InstalledDistribution:
    """Create a local production branch and run the public installer for each shell."""

    def __init__(self, directory):
        """Install the release manifest in a disposable home.

        :param pathlib.Path directory: The empty fixture directory that also holds the local
            Git origin.
        :returns: None.
        :rtype: None
        :raises subprocess.CalledProcessError: Git cannot create or clone the fixture distribution.
        :raises RuntimeError: The installer failed and supplied a diagnostic.
        :raises OSError: The fixture cannot copy the manifest or launch an installer.
        """
        # 1. Copy the files and directories listed in the release manifest.
        distribution = directory / "distribution"
        distribution.mkdir()
        self.home = directory / "seed"
        self.home.mkdir()
        manifest = ROOT / "scripts/release-files.txt"
        for item in manifest.read_text().splitlines():
            if not item or item.startswith("#"):
                continue
            source = ROOT / item
            if source.is_dir():
                shutil.copytree(source, distribution / item)
            else:
                shutil.copy2(source, distribution / item)
        # 2. Commit the fixture distribution locally and clone it into the seed home.
        env = {
            "HOME": str(self.home),
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "USER": "fixture",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        # 2.1 Use an offline wheel directory when testing an unpublished release.
        if "PIP_FIND_LINKS" in os.environ:
            env.update(PIP_FIND_LINKS=os.environ["PIP_FIND_LINKS"], PIP_NO_INDEX="1")
        for command in (
            ["git", "init", "-b", "production"],
            ["git", "add", "."],
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "Local release",
            ],
            ["git", "clone", str(distribution), str(self.home / "dotfiles")],
        ):
            subprocess.run(
                command, cwd=distribution, env=env, check=True, capture_output=True
            )
        # 3. Run the installer for each shell available on the test host.
        self.shells = [shell for shell in ("bash", "zsh") if shutil.which(shell)]
        for shell in self.shells:
            (self.home / ("." + shell + "rc")).touch()
            result = subprocess.run(
                ["bash", "install", shell],
                cwd=self.home / "dotfiles",
                env=env,
                capture_output=True,
                text=True,
            )
            if result.returncode:
                raise RuntimeError(
                    f"The {shell} fixture installation failed:\n{result.stdout}\n{result.stderr}"
                )

    def provision(self, home):
        """Give each test identity an independent copy of the clean installation.

        :param pathlib.Path home: The new private fixture home for a client or the host.
        :returns: None.
        :rtype: None
        :raises OSError: The destination exists or the fixture cannot copy the installation.
        """
        # 1. Copy the seed home, including its startup files and local Git configuration.
        shutil.copytree(self.home, home, ignore=shutil.ignore_patterns(".local"))
        # 2. Share only the installed interpreter. Keep credentials and policies separate.
        (home / ".local").symlink_to(self.home / ".local", target_is_directory=True)


class InstalledHelpers(unittest.TestCase):
    """Check both public shells without access to any site package."""

    @classmethod
    def setUpClass(cls):
        """Build a shared release fixture and register its cleanup after this suite.

        :returns: None.
        :rtype: None
        :raises subprocess.CalledProcessError: Git cannot prepare the fixture distribution.
        :raises RuntimeError: The disposable distribution fails to install.
        """
        # 1. Share one installed distribution across the class and register its cleanup.
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.distribution = InstalledDistribution(Path(temp.name).resolve())

    def setUp(self):
        """Prepare a separate user and a conflicting command directory.

        :returns: None.
        :rtype: None
        :raises OSError: The temporary home or local registration cannot be created.
        """
        # 1. Keep each user's configuration separate from the clean installation.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / "client"
        self.distribution.provision(self.home)
        self.cwd = root / "unrelated"
        (self.cwd / ".eci").mkdir(parents=True)

    def test_upgrade(self):
        """Check that a failed runtime setup leaves the existing shell configuration intact.

        :returns: None.
        :rtype: None
        :raises AssertionError: An update hides failure or loses the existing startup block.
        :raises OSError: The fixture cannot write the shell configuration or run the updater.
        """
        # 1. Remove only this account's interpreter link and prevent package downloads.
        home = self.home
        runtime = home / ".local"
        runtime.unlink()
        rc = home / ".bashrc"
        old = (
            "# local preference\n# Dotfile installation start\n"
            "# old\n# Dotfile installation end\n"
        )
        target = home / "preferences"
        rc.rename(target)
        target.write_text(old)
        target.chmod(0o640)
        rc.symlink_to(target)
        env = {
            "HOME": str(home),
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "PIP_NO_INDEX": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        command = ["bash", "update", "bash"]
        result = subprocess.run(
            command, cwd=home / "dotfiles", env=env, capture_output=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(rc.read_text(), old)
        # 2. Supply the isolated runtime and interrupt replacement of the startup file.
        if runtime.exists():
            shutil.rmtree(runtime)
        runtime.symlink_to(self.distribution.home / ".local", target_is_directory=True)
        tools = home / "tools"
        tools.mkdir()
        failed_move = tools / "mv"
        failed_move.write_text("#!/bin/sh\nexit 1\n")
        failed_move.chmod(0o700)
        failed = subprocess.run(
            command,
            cwd=home / "dotfiles",
            env={**env, "PATH": str(tools) + ":" + env["PATH"]},
            capture_output=True,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(target.read_text(), old)
        self.assertFalse(list(home.glob("preferences.????????")))
        # 3. Update the file twice and preserve the link and access mode.
        for _ in range(2):
            previous_inode = target.stat().st_ino
            result = subprocess.run(
                command, cwd=home / "dotfiles", env=env, capture_output=True
            )
            self.assertTrue(rc.is_symlink())
            self.assertNotEqual(target.stat().st_ino, previous_inode)
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertEqual(result.returncode, 0, result.stderr)
            updated = rc.read_text()
            self.assertTrue(updated.startswith("# local preference\n"))
            self.assertEqual(updated.count("# Dotfile installation start"), 1)
            self.assertIn("print_utilities.sh", updated)

    def test_runtime_repair(self):
        """Recover a broken virtual-environment interpreter using installed packages.

        :returns: None after checking the repaired interpreter and helper output.
        :rtype: None
        :raises AssertionError: If the installer cannot recover a broken link.
        :raises OSError: If the fixture cannot replace its interpreter or start the installer.
        """
        # 1. Give the client an independent runtime whose interpreter points to a removed base.
        home = self.home
        local = home / ".local"
        local.unlink()
        runtime = local / "share/dotfiles/venv"
        (runtime / "bin").mkdir(parents=True)
        (runtime / "sentinel").write_text("keep")
        (runtime / "bin/python").symlink_to(home / "removed-python")
        (runtime / "bin/python3").symlink_to(home / "removed-python")
        env = {
            "HOME": str(home),
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        if "PIP_FIND_LINKS" in os.environ:
            env.update(PIP_FIND_LINKS=os.environ["PIP_FIND_LINKS"], PIP_NO_INDEX="1")
        # 2. Load the helpers before repair and print the exact message through the fallback.
        result = subprocess.run(
            ["bash", "-c", '. ./src/bash/functions; imsg "$1"', "test", "booting"],
            cwd=home / "dotfiles",
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout, "booting\n")
        repaired = subprocess.run(
            ["bash", "update", "bash"],
            cwd=home / "dotfiles",
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertIn("INFORMATION", repaired.stdout)

        (backup,) = runtime.parent.glob("venv.backup.*/venv/sentinel")
        self.assertEqual(backup.read_text(), "keep")

    def test_installed_messages(self):
        """Check the shell helpers outside the checkout with an isolated home.

        :returns: None.
        :rtype: None
        :raises AssertionError: The formatter changes the level or executes the message.
        :raises subprocess.CalledProcessError: The shell cannot load the installed module.
        :raises OSError: The shell cannot start.
        """
        # 1. Pass literal shell syntax through the installed helper as a single argument.
        home = self.home
        for shell in self.distribution.shells:
            with self.subTest(shell=shell):
                result = subprocess.run(
                    [
                        shell,
                        "-c",
                        '. "$1" >/dev/null; imsg "$2"; nmsg info; nmsg ok; nmsg fail; nmsg warn',
                        "test",
                        str(home / ("." + shell + "rc")),
                        "--$(touch intercepted)",
                    ],
                    cwd=self.cwd,
                    env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("INFORMATION", result.stdout)
                self.assertIn("--$(touch intercepted)", result.stdout)
                for text in ("info", "ok", "fail", "warn"):
                    self.assertTrue(
                        any(
                            "NOTICE" in line and text in line
                            for line in result.stdout.splitlines()
                        )
                    )
                self.assertFalse((self.cwd / "intercepted").exists())

    def test_compose_profile(self):
        """Route the review profile through Compose and reject extra arguments.

        :returns: None.
        :rtype: None
        :raises AssertionError: A shell starts a stale task or changes arguments or status.
        """
        # 1. Record unrelated task arguments and simulate a Docker failure in each shell.
        (self.cwd / ".eci/compose-tasks").write_text("review\n")
        handler = self.cwd / ".eci/compose-task"
        handler.write_text(
            '#!/bin/sh\ntouch intercepted\nprintf "%s\\n" "$@"\nexit 46\n'
        )
        commands = {
            "dcpu": "up --exit-code-from review",
            "dcpub": "up --build --exit-code-from review",
            "dcpd": "down",
            "dcpb": "build",
            "dcpud": "up -d",
        }
        for shell in self.distribution.shells:
            home = self.home

            def invoke(*args):
                """Run a helper with literal arguments in a new installed shell.

                :param str args: The helper name and its ordered arguments.
                :returns: The exit status and both captured streams.
                :rtype: subprocess.CompletedProcess
                :raises OSError: The shell cannot start.
                """
                # 1. Source the installed functions and bypass Docker Desktop housekeeping.
                return subprocess.run(
                    [
                        shell,
                        "-c",
                        '. "$1" >/dev/null; shift; '
                        'docker() { if [ "$4" = config ]; then echo review; '
                        'else echo "$@"; return 47; fi; }; "$@"',
                        "test",
                        str(home / ("." + shell + "rc")),
                        *args,
                    ],
                    cwd=self.cwd,
                    env={
                        "HOME": str(home),
                        "PATH": "/usr/bin:/bin",
                        "DOCKER_HOST": "test",
                    },
                    capture_output=True,
                    text=True,
                )

            # 2. Test each profile operation and prevent any dispatch for stale commands.
            marker = self.cwd / "intercepted"
            marker.unlink(missing_ok=True)
            for helper, operation in commands.items():
                result = invoke(helper, "review")
                self.assertEqual(result.returncode, 47, result.stderr)
                self.assertEqual(
                    result.stdout.strip(), "compose --profile review " + operation
                )
                invalid = invoke(helper, "review", "extra")
                self.assertEqual(invalid.returncode, 2, invalid.stderr)
                self.assertEqual(invalid.stdout, "")
                self.assertIn("C_SYNTAX", invalid.stderr)
            self.assertFalse(marker.exists())

    def test_server_commands(self):
        """Run server commands from an unrelated directory without a site package.

        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot install command doubles or launch a shell.
        :raises AssertionError: A command changes the lifecycle or masks failure.
        """
        # 1. Log the commands that would use the checkout or Docker daemon.
        tools = self.home / "tools"
        tools.mkdir()
        for name in ("git", "docker"):
            command = tools / name
            command.write_text(
                "#!/bin/bash\n"
                f'echo "{name} $*" >> "$CALLS"\n'
                f'if [[ "{name} $*" == "$FAIL" ]]; then exit 47; fi\n'
                'case "$*" in\n'
                '  "compose --profile production config --images")\n'
                '    echo "${APP-registry.example/demo:production}"; echo "${PROXY:-nginx:latest}" ;;\n'
                '  "image inspect "*) echo current ;;\n'
                '  "compose --profile production ps --all --orphans=false -q") echo "${CONTAINER-app}" ;;\n'
                '  "container inspect "*) [[ "${!#}" == stopped ]] && ACTIVE=false\n'
                '    echo "${REF-registry.example/demo:production} '
                '${RUNNING-current} ${ACTIVE-true}" ;;\n'
                'esac\n'
            )
            command.chmod(0o700)
        # 1.1 Advertise both tasks before the user registers this checkout.
        tasks = self.home / "demo/.eci"
        tasks.mkdir(parents=True)
        (tasks / "compose-tasks").write_text("production\nstaging\n")
        handler = tasks / "compose-task"
        handler.write_text('#!/bin/sh\necho "handler $*" >> "$CALLS"\n')
        handler.chmod(0o700)
        calls = self.home / "calls"
        env = {
            "HOME": str(self.home),
            "PATH": f"{tools}:/usr/bin:/bin",
            "CALLS": str(calls),
        }
        app_pull = "docker pull registry.example/demo:production"
        commands = {
            "start": [
                "git switch production",
                "git pull",
                "docker info",
                "docker compose --profile production config --images",
                app_pull,
                "docker image inspect --format {{.Id}} registry.example/demo:production",
                "docker compose --profile production up -d",
                "docker compose --profile production ps --all --orphans=false -q",
                "docker container inspect --format {{.Config.Image}} {{.Image}} {{.State.Running}} app",
            ],
            "stop": ["docker compose --profile production down"],
        }
        commands["restart"] = commands["stop"] + commands["start"]
        # 2. Require Compose for unregistered services, even with a matching task.
        for action, expected in commands.items():
            with self.subTest(action=action):
                calls.write_text("")
                executable = self.home / "dotfiles/bin" / f"{action}-server"
                result = subprocess.run(
                    [str(executable), "demo"],
                    cwd=self.cwd,
                    env=env,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls.read_text().splitlines(), expected)
        restart = self.home / "dotfiles/bin/restart-server"
        calls.write_text("")
        result = subprocess.run(
            [str(restart), "demo", "staging"],
            cwd=self.cwd,
            env={**env, "FAIL": "docker compose --profile staging down"},
            capture_output=True,
        )
        self.assertEqual(result.returncode, 47, result.stderr)
        self.assertEqual(
            calls.read_text().splitlines(), ["docker compose --profile staging down"]
        )

        # 2.1 A stale shell default must not redirect a pull or mask an old container.
        proxy = "proxy.example/ecisite:squid-proxy"
        for shell in self.distribution.shells:
            for override, status in (
                ({"PROXY": proxy}, 0),
                ({"APP": "demo:production", "REF": "demo:production", "PROXY": "ecisite:squid-proxy"}, 0),
                ({"CONTAINER": "app\nstopped"}, 1),
                ({"FAIL": app_pull}, 47),
                ({"RUNNING": "stale"}, 1),
                ({"CONTAINER": ""}, 1),
                ({"ACTIVE": "false"}, 1),
                ({"REF": "nginx:latest"}, 1),
                ({"FAIL": "docker compose --profile production ps --all --orphans=false -q"}, 47),
            ):
                with self.subTest(shell=shell, override=override):
                    calls.write_text("")
                    result = subprocess.run(
                        [shell, "-c", "restart-server demo"],
                        cwd=self.cwd,
                        env={
                            **env, **override,
                            "PATH": f"{restart.parent}:{env['PATH']}",
                            "AWSECR": "old.example",
                        },
                        capture_output=True,
                    )
                    log = calls.read_text().splitlines()
                    self.assertIn("docker pull " + override.get("APP", "registry.example/demo:production"), log)
                    self.assertEqual(result.returncode, status, result.stderr)
                    if "PROXY" in override:
                        self.assertIn("docker pull " + override["PROXY"], log)
                    elif override.get("FAIL") == app_pull:
                        self.assertEqual(log[-1], app_pull)
                    elif "RUNNING" in override:
                        self.assertIn(b"stale", result.stderr)
                        self.assertNotIn(b"Server started successfully", result.stdout)

        # 3. Register the same checkout and verify the complete handler sequence.
        (self.home / ".config/eci/services/demo").mkdir(parents=True)
        calls.write_text("")
        result = subprocess.run(
            [str(restart), "demo"], cwd=self.cwd, env=env, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            calls.read_text().splitlines(),
            [
                "handler down production",
                "git switch production",
                "git pull",
                "handler prepare production",
                "handler up-detached production",
            ],
        )
        # 4. A missing registered handler must stop the restart before Git runs.
        handler.unlink()
        calls.write_text("")
        result = subprocess.run(
            [str(restart), "demo"], cwd=self.cwd, env=env, capture_output=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls.read_text(), "")

    def test_start_rejects_tracked_path(self):
        """Reject a tracked filename when the checkout lacks a branch of that name.

        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot edit a file or launch the command.
        :raises AssertionError: Startup restores the file or reaches Docker.
        """
        # 1. Edit a tracked file in the fixture's local production clone.
        checkout = self.home / "dotfiles"
        tracked = checkout / "README.md"
        tracked.write_text("local edit")
        docker = self.cwd / "docker"
        docker.write_text("#!/bin/sh\ntouch docker-called\nexit 1\n")
        docker.chmod(0o700)
        # 2. Run real Git and check that startup leaves the edit in place.
        result = subprocess.run(
            [str(checkout / "bin/start-server"), checkout.name, tracked.name],
            cwd=self.cwd,
            env={"HOME": str(self.home), "PATH": f"{self.cwd}:/usr/bin:/bin"},
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(tracked.read_text(), "local edit")
        self.assertFalse((checkout / "docker-called").exists())

    def test_interactive_site_initialization(self):
        """Link a clean production checkout only when an interactive shell opens.

        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot prepare the checkout or start the shells.
        :raises subprocess.CalledProcessError: The fixture Git command fails.
        :raises AssertionError: Startup mishandles a missing or existing site link.
        """
        # 1. Use a local checkout and a fixture target with the site install interface.
        shared = self.home / ".local"
        shared.unlink()
        prefix = shared / "share/dotfiles"
        prefix.mkdir(parents=True)
        (prefix / "venv").symlink_to(
            self.distribution.home / ".local/share/dotfiles/venv"
        )
        site = prefix / "site"
        checkout = self.home / "pysrc/ECIHelper"
        operations = checkout / "operations"
        operations.mkdir(parents=True)
        (operations / "Makefile").write_text(
            'install:\n\tln -s "$(CURDIR)" "$$HOME/.local/share/dotfiles/site"\n'
        )
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        for command in (
            ["git", "init", "-b", "production"],
            [
                "git",
                "remote",
                "add",
                "origin",
                "https://github.com/ec-intl/ECIHelper.git",
            ],
            ["git", "add", "."],
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "Site files",
            ],
        ):
            subprocess.run(
                command, cwd=checkout, env=env, capture_output=True, check=True
            )
        # 1.1 Keep Git clean while offering Make a higher-priority default file.
        (checkout / ".git/info/exclude").write_text("operations/GNUmakefile\n")
        (operations / "GNUmakefile").write_text("install:\n\t@false\n")
        # 2. Check noninteractive sourcing and initialization from both shell startup files.
        for shell in self.distribution.shells:
            with self.subTest(shell=shell):
                subprocess.run(
                    [shell, "-c", '. "$HOME/dotfiles/src/bash/functions"'],
                    cwd=self.cwd,
                    env=env,
                    capture_output=True,
                    check=True,
                )
                self.assertFalse(site.is_symlink())
                args = [shell, "-ic", "true"]
                subprocess.run(
                    args, cwd=self.cwd, env=env, capture_output=True, check=True
                )
                self.assertEqual(site.resolve(), operations)
                site.unlink()
                # 3. Leave an existing site link untouched, even if its target is absent.
                existing = prefix / "previous-site"
                site.symlink_to(existing)
                subprocess.run(
                    args, cwd=self.cwd, env=env, capture_output=True, check=True
                )
                self.assertEqual(site.readlink(), existing)
                site.unlink()
                # 4. Leave an edited ECIHelper repository unlinked.
                local_file = checkout / "untracked"
                local_file.touch()
                subprocess.run(
                    args, cwd=self.cwd, env=env, capture_output=True, check=True
                )
                self.assertFalse(site.is_symlink())
                local_file.unlink()
