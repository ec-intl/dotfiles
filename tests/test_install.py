"""Verify public installations, updates and optional site command dispatch."""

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

    def test_formatter_before_reinstall(self):
        """Keep the previous formatter available after a checkout-only update.

        :returns: None.
        :rtype: None
        :raises OSError: The account cannot link the formatter.
        :raises AssertionError: The shell loses the formatted message.
        :raises subprocess.CalledProcessError: The shell cannot load its helpers.
        """
        # 1. Simulate a production pull before the installer creates the new runtime.
        local = self.home / ".local"
        local.unlink()
        previous = local / "share/dcpu/operator"
        previous.parent.mkdir(parents=True)
        previous.symlink_to(self.distribution.home / ".local/share/dotfiles/venv")
        # 2. Simulate an interrupted installation with a nonfunctional interpreter.
        current = local / "share/dotfiles/venv/bin/python"
        current.parent.mkdir(parents=True)
        current.write_text("#!/bin/sh\nexit 1\n")
        current.chmod(0o755)
        # 3. Confirm both shells still use the previous formatter.
        for shell in self.distribution.shells:
            result = subprocess.run(
                [shell, "-c", ". ./src/bash/functions; imsg ready"],
                cwd=self.home / "dotfiles",
                env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("INFORMATION", result.stdout)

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

    def test_operator_profile(self):
        """Route the operator profile through Compose and reject retired commands.

        :returns: None.
        :rtype: None
        :raises AssertionError: A shell starts a stale task or changes arguments or status.
        """
        # 1. Record unrelated task arguments and simulate a Docker failure in each shell.
        (self.cwd / ".eci/compose-tasks").write_text("operator\n")
        handler = self.cwd / ".eci/compose-task"
        handler.write_text(
            '#!/bin/sh\ntouch intercepted\nprintf "%s\\n" "$@"\nexit 46\n'
        )
        commands = {
            "dcpu": "up",
            "dcpub": "up --build",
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
                        '. "$1" >/dev/null; shift; docker() { echo "$@"; return 47; }; "$@"',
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
                result = invoke(helper, "operator")
                self.assertEqual(result.returncode, 47, result.stderr)
                self.assertEqual(
                    result.stdout.strip(), "compose --profile operator " + operation
                )
                for verb in ("start", "check", "submit", "status", "result", "recover"):
                    stale = invoke(helper, "operator", verb)
                    self.assertEqual(stale.returncode, 2, stale.stderr)
                    self.assertEqual(stale.stdout, "")
                    self.assertIn("C_SYNTAX", stale.stderr)
            self.assertFalse(marker.exists())
            # 3. Reject arguments for unrelated legacy tasks before dispatch.
            for helper in commands:
                other = invoke(helper, "station-ec2", "extra")
                self.assertEqual(other.returncode, 2)
                self.assertEqual(other.stdout, "")
            self.assertFalse(marker.exists())

    def test_site_commands(self):
        """Check private server dispatch and the removal of retired entry points.

        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot install its command doubles or start a shell.
        :raises AssertionError: A command reads local code or changes its arguments.
        """
        # 1. A public installation must never run commands from the caller's directory.
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        (self.cwd / "Makefile").write_text("$(shell touch intercepted)\n")
        for command in ("start-server", "stop-server", "restart-server"):
            result = subprocess.run(
                [str(self.home / "dotfiles/bin" / command), "demo"],
                cwd=self.cwd,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("C_INSTALL", result.stderr)
        for shell in self.distribution.shells:
            result = subprocess.run(
                [
                    shell,
                    "-c",
                    '. "$1" >/dev/null && ! command -v eci-operator',
                    "test",
                    str(self.home / ("." + shell + "rc")),
                ],
                cwd=self.cwd,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        for target in ("check-operator", "operator-start", "operator-client"):
            result = subprocess.run(
                ["make", "-n", target],
                cwd=self.home / "dotfiles",
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)

        # 2. Put doubles in this user's site directory without changing the shared seed.
        shared = self.home / ".local"
        shared.unlink()
        site = shared / "share/dotfiles/site"
        site.mkdir(parents=True)
        (shared / "share/dotfiles/venv").symlink_to(
            self.distribution.home / ".local/share/dotfiles/venv"
        )
        (site / "server-startup.sh").write_text(
            "".join(
                f'_eci_{action}_server() {{ echo "{action} $*"; return 47; }}\n'
                for action in ("start", "stop", "restart")
            )
        )
        # 3. Check the installed server commands from an unrelated directory.
        for action in ("start", "stop", "restart"):
            result = subprocess.run(
                [str(self.home / "dotfiles/bin" / f"{action}-server"), "demo"],
                cwd=self.cwd,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 47, result.stderr)
            self.assertEqual(result.stdout.strip(), f"{action} demo")
        self.assertFalse((self.cwd / "intercepted").exists())
