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
                    "#!/bin/sh\n"
                    'printf "%s\\n" "$@" > "$DOCKER_LOG"\n'
                    'if [ "$4" = config ] && [ "$5" = --services ]; then\n'
                    '  printf "%s\\n" "$SERVICES"\n'
                    '  exit "$CONFIG_STATUS"\n'
                    "fi\n"
                    'echo "Aborting on container exit..."\n'
                    'echo "worker | Aborting on container exit..." >&2\n'
                    'echo "worker exited with code $DOCKER_STATUS" >&2\n'
                    'exit "$DOCKER_STATUS"\n'
                )
                binary.chmod(0o755)
                log = root / "docker-args"
                env = dict(
                    os.environ,
                    PATH=folder + os.pathsep + os.environ["PATH"],
                    HOME=folder,
                    DOCKER_LOG=str(log),
                    DOCKER_STATUS="47",
                    CONFIG_STATUS="0",
                    SERVICES="worker",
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
                    if (
                        env["SERVICES"] == "worker"
                        and args[1:] == ("worker",)
                        and env["CONFIG_STATUS"] == "0"
                    ):
                        self.assertEqual(
                            result.stdout.strip(),
                            "Stopping Compose after container exit.",
                        )
                        self.assertEqual(
                            result.stderr.splitlines(),
                            [
                                "worker | Aborting on container exit...",
                                "worker exited with code " + env["DOCKER_STATUS"],
                            ],
                        )
                    return result.returncode, (
                        log.read_text().splitlines() if log.exists() else []
                    )

                # 2. Install a stale registration that would leave a marker if invoked.
                (root / ".eci").mkdir()
                (root / ".eci/compose-tasks").write_text("preview\nreview\n*\n")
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
                        ("generate", "extra"),
                    ):
                        self.assertEqual(run(helper, *invalid), (2, []))
                # 4. Select a single matching service and pass through its exit status.
                prefix = ["compose", "--profile", "worker"]
                for helper in ("dcpu", "dcpub"):
                    args = [*prefix, *operations[helper]]
                    for code in (0, 47):
                        env.update(SERVICES="worker", DOCKER_STATUS=str(code))
                        self.assertEqual(
                            run(helper, "worker"),
                            (code, [*args, "--exit-code-from", "worker"]),
                        )
                    # 4.1 Preserve the whole project when other services participate.
                    env["SERVICES"] = "worker\ncache"
                    self.assertEqual(run(helper, "worker"), (47, args))
                    # 4.2 Stop before up when Compose cannot resolve the project.
                    env["CONFIG_STATUS"] = "19"
                    self.assertEqual(
                        run(helper, "worker"), (19, [*prefix, "config", "--services"])
                    )
                    # 4.3 Wildcard and CI profiles bypass service discovery.
                    for name in ("*", "ci-testing", "ci-linting", "ci-docs"):
                        self.assertEqual(
                            run(helper, name),
                            (47, ["compose", "--profile", name, *operations[helper]]),
                        )
                    env["CONFIG_STATUS"] = "0"
                self.assertFalse((root / "intercepted").exists())
