"""Exercise the company Compose interface without changing a user's shell."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ComposeProfiles(unittest.TestCase):
    """Compose helpers select profiles and preserve Docker's exit status."""

    def test_dispatch_in_supported_shells(self):
        """Verify normal profiles, stale registrations and invalid arguments.

        :returns: None.
        :rtype: None
        :raises AssertionError: A helper invokes a local task or changes Docker's arguments
            or exit status.
        """
        # 1. Load the wrappers in fresh shells with only fixture executables.
        source = (ROOT / "src/bash/functions").read_text()
        functions = source.split("# Docker compose functions", 1)[1].split(
            "# Run functions", 1
        )[0]
        for shell in ("bash", "zsh"):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "functions").write_text(functions)
                binary = root / "docker"
                binary.write_text(
                    '#!/bin/sh\nprintf "%s\\n" "$@" > "$DOCKER_LOG"\nexit "$DOCKER_STATUS"\n'
                )
                binary.chmod(0o755)
                log = root / "docker-args"
                env = dict(
                    os.environ,
                    PATH=folder + os.pathsep + os.environ["PATH"],
                    HOME=folder,
                    DOCKER_LOG=str(log),
                    DOCKER_STATUS="47",
                )

                def run(*args):
                    """Run the helper and capture its exit status and Docker arguments.

                    :param tuple[str, ...] args: The shell helper and its arguments.
                    :returns: The shell status and the recorded Docker arguments.
                    :rtype: tuple[int, list[str]]
                    :raises OSError: The shell cannot start or a fixture file cannot be read.
                    """
                    # 1. Reset the log and pass literal arguments through a fresh shell.
                    log.unlink(missing_ok=True)
                    result = subprocess.run(
                        [
                            shell,
                            "-c",
                            '. ./functions; emsg() { printf "%s\\n" "$1"; }; "$@"',
                            "test",
                            *args,
                        ],
                        cwd=folder,
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    return result.returncode, (
                        log.read_text().splitlines() if log.exists() else []
                    )

                # 2. Install a stale registration that would leave a marker if invoked.
                (root / ".eci").mkdir()
                (root / ".eci/compose-tasks").write_text("preview\noperator\n*\n")
                handler = root / ".eci/compose-task"
                handler.write_text("#!/bin/sh\ntouch intercepted\nexit 46\n")
                handler.chmod(0o755)
                operations = {
                    "dcpu": ["up"],
                    "dcpub": ["up", "--build"],
                    "dcpd": ["down"],
                    "dcpb": ["build"],
                    "dcpud": ["up", "-d"],
                }
                # 3. Check plain and registered profiles, then reject invalid argument vectors.
                for helper, operation in operations.items():
                    for profile in (
                        "production",
                        "preview",
                        "operator",
                        "review",
                        "generate",
                        "upload",
                        "*",
                    ):
                        self.assertEqual(
                            run(helper, profile),
                            (47, ["compose", "--profile", profile, *operation]),
                        )
                    for invalid in (
                        (),
                        ("--help",),
                        ("../preview",),
                        ("preview;echo bad",),
                        ("preview", "two words"),
                        ("operator", "start"),
                    ):
                        self.assertEqual(run(helper, *invalid), (2, []))
                self.assertFalse((root / "intercepted").exists())
