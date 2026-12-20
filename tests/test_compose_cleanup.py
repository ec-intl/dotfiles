"""Exercise housekeeping without touching a live Docker engine."""

import json
import os
import runpy
import shutil
import signal
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "src/bash"
MODULE = runpy.run_path(str(SOURCE / "compose_cleanup.py"))


class CleanupTests(unittest.TestCase):
    """Protect retention, ownership and dispatch boundaries."""

    def setUp(self):
        """Build an isolated cleanup object for each test."""
        # 1. Inject a Docker double so no test can contact the real engine.
        self.client = Mock(spec=MODULE["DockerDesktop"])
        self.policy = MODULE["ImageRetention"]()
        self.cleanup = MODULE["ComposeCleanup"](self.client, self.policy, Path.cwd())

    def test_retention(self):
        """Expire an old image only when it has no protected use."""
        # 1. Treat the policy boundary and container references as protected.
        now = datetime.now(timezone.utc)
        cutoff = self.policy.cutoff(now)
        image = {"Id": "id", "Created": cutoff.isoformat(), "Config": {}}
        eligible = self.policy.eligible
        self.assertFalse(eligible(image, set(), cutoff))
        image["Created"] = (cutoff - MODULE["RETENTION"]).isoformat()
        self.assertTrue(eligible(image, set(), cutoff))
        self.assertFalse(eligible(image, {"id"}, cutoff))
        # 2. Check aliases, deployment tags and service ownership independently.
        named = dict(image, RepoTags=["example:current"])
        self.assertFalse(eligible(named, set(), cutoff))
        image["Config"]["Labels"] = {"com.docker.compose.service": "ci-external"}
        self.assertFalse(eligible(named, set(), cutoff))
        image["Config"]["Labels"] = {"com.docker.compose.service": "ci-testing"}
        self.assertTrue(eligible(named, set(), cutoff))
        # 3. Confirm independent safeguards still apply to a supported CI service.
        for tags in (["x", "y"], ["backup"], ["production"], ["rollback"]):
            self.assertFalse(eligible(dict(image, RepoTags=tags), set(), cutoff))
        published = dict(named, RepoDigests=["example@sha256:" + "a" * 64])
        self.assertFalse(eligible(published, set(), cutoff))
        image["Config"]["Labels"] = {"com.docker.compose.service": "database"}
        self.assertFalse(eligible(image, set(), cutoff))

    def test_container_ownership(self):
        """Only a disposable container belonging to this invocation can leave."""
        # 1. Model an exited CI service from the current checkout.
        labels = {
            "com.docker.compose.service": "ci-testing",
            "com.docker.compose.project.working_dir": str(Path.cwd()),
            "com.ec-intl.run": "own",
        }
        item = {
            "State": {"Status": "exited"},
            "Mounts": [],
            "Config": {"Labels": labels},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
        }
        check = self.cleanup.disposable
        self.assertTrue(check(item, "own"))
        # 2. Preserve other invocations, mounted data and live processes.
        self.assertFalse(check(item, "other"))
        self.assertFalse(check(dict(item, Mounts=["volume"]), "own"))
        self.assertFalse(check(dict(item, State={"Status": "running"}), "own"))

    def test_automatic_label(self):
        """Use Compose's file selection and protect a retained service on reuse.

        :returns: None.
        :rtype: None
        :raises AssertionError: The helper changes the inputs, ownership or status.
        :raises OSError: The fixture cannot access the temporary files.
        """
        # 1. Simulate the environment Compose read from a checkout with no default file.
        task = "ci-testing"
        self.client.context = MODULE["CONTEXT"]
        self.client.run.return_value = ""
        model = {"name": "fixture", "services": {task: {}}}
        files = ["ci.yaml", "extra config.yaml"]
        with tempfile.TemporaryDirectory() as directory:
            self.cleanup.directory = Path(directory)
            source = self.cleanup.directory / ".env"
            selection = (
                "COMPOSE_FILE=ci.yaml,extra config.yaml\nCOMPOSE_PATH_SEPARATOR=,\n"
            )
            source.write_text(selection)

            def render(args, **_options):
                """Supply the selected files and the resolved model for each query.

                :param list[str] args: The Docker command and arguments.
                :param dict _options: The subprocess stream options.
                :returns: The interpolation settings or the rendered service.
                :rtype: str
                :raises OSError: The fixture cannot read the overlay or environment.
                :raises AssertionError: The helper supplies an unexpected file or label.
                """
                # 1. Read the selection separately from the ordinary model.
                if args[-1] == "--environment":
                    return source.read_text()
                result = json.loads(json.dumps(model))
                if "-f" in args:
                    # 2. Inspect the actual overlay before the helper removes it.
                    paths = [args[i + 1] for i, arg in enumerate(args) if arg == "-f"]
                    self.assertEqual(paths[:-1], files)
                    labels = {MODULE["RUN_LABEL"]: "first"}
                    overlay = json.loads(Path(paths[-1]).read_text())
                    self.assertEqual(overlay, {"services": {task: {"labels": labels}}})
                    result.update(overlay)
                return json.dumps(result)

            # 2. Launch the first build and verify its label and temporary file lifetime.
            with patch.dict(os.environ, {}, clear=True), patch(
                "subprocess.check_output", side_effect=render
            ), patch("subprocess.call", return_value=47) as call:
                self.assertEqual(self.cleanup.profile(task, "up-build", "first"), 47)
                args = call.call_args.args[0]
                self.assertIn("-f", args)
                self.assertIn("--no-recreate", args)
                self.assertIn("--build", args)
                self.assertFalse(Path(args[args.index("up") - 1]).exists())
                self.assertEqual(source.read_text(), selection)
                # 3. A previous writable layer needs both its original ID and label.
                self.client.run.return_value = "retained"
                self.cleanup.profile(task, "up", "second")
                args = call.call_args.args[0]
                self.assertNotIn("-f", args)
                self.assertIn("--no-recreate", args)
                self.assertNotIn("--build", args)

    def test_profile_fallback(self):
        """Protect retained containers even when Compose cannot render a model.

        :returns: None.
        :rtype: None
        :raises AssertionError: A fallback can replace a container or mask a failure.
        """
        # 1. Fail discovery and let the foreground command determine the exit status.
        self.client.context = MODULE["CONTEXT"]
        error = subprocess.CalledProcessError(1, "docker")
        with patch("subprocess.check_output", side_effect=error), patch(
            "subprocess.call", return_value=47
        ) as call:
            self.assertEqual(self.cleanup.profile("ci-docs", "up-build", "own"), 47)
            args = call.call_args.args[0]
            self.assertNotIn("-f", args)
            self.assertIn("--no-recreate", args)
            self.assertIn("--build", args)

    def test_preserve_configuration(self):
        """Reject overrides that replace ownership or change other settings.

        :returns: None.
        :rtype: None
        :raises AssertionError: The helper applies an unsafe overlay.
        :raises OSError: The fixture cannot create its private overlay.
        """
        # 1. Offer a mounted service, an existing owner and a changed image.
        self.client.context = MODULE["CONTEXT"]
        self.client.run.return_value = ""
        task = "ci-testing"
        for service in (
            {"volumes": ["data"]},
            {"labels": {MODULE["RUN_LABEL"]: "other"}},
            {"image": "original"},
        ):
            original = {"name": "fixture", "services": {task: service}}
            changed = {
                "name": "fixture",
                "services": {
                    task: {"image": "changed", "labels": {MODULE["RUN_LABEL"]: "own"}}
                },
            }
            answers = [
                "COMPOSE_FILE=ci.yaml",
                json.dumps(original),
                json.dumps(changed),
            ]
            # 2. Check the actual foreground arguments in each fallback.
            with self.subTest(service=service), patch(
                "subprocess.check_output", side_effect=answers
            ) as render, patch("subprocess.call", return_value=0) as call:
                self.cleanup.profile(task, "up", "own")
                args = call.call_args.args[0]
                self.assertNotIn("-f", args)
                self.assertIn("--no-recreate", args)
                self.assertEqual(render.call_count, 3 if "image" in service else 2)

    def test_profile_signal(self):
        """Deliver SIGTERM to the Compose double in both supported shells.

        :returns: None.
        :rtype: None
        :raises AssertionError: A wrapper masks the signal or omits the exit hook.
        :raises OSError: The fixture cannot install the helper or run a shell.
        """
        # 1. Install the real dispatcher with isolated entry and exit hooks.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            helper = root / "dotfiles/src/bash/compose_cleanup.py"
            helper.parent.mkdir(parents=True)
            shutil.copy2(SOURCE / helper.name, helper)
            (root / "dotfiles/Makefile").write_text(
                "before:\n\t@echo run:snapshot\nafter:\n\t@touch after\n"
            )
            binary = root / "docker"
            binary.write_text(
                '#!/bin/sh\ncase " $* " in *" config "*) exit 1 ;; esac\n'
                'echo "$@" > command\nkill -TERM "$$"\n'
            )
            binary.chmod(0o755)
            env = {"HOME": folder, "PATH": folder + os.pathsep + os.environ["PATH"]}
            # 2. Check a real signal, the selected operation and the exit trap.
            for shell in ("bash", "zsh"):
                if not shutil.which(shell):
                    continue
                for command in ("dcpu", "dcpub"):
                    result = subprocess.run(
                        [
                            shell,
                            "-c",
                            '. "$1"; "$2" ci-linting',
                            "test",
                            str(SOURCE / "functions"),
                            command,
                        ],
                        cwd=root,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode, 128 + signal.SIGTERM, result.stderr
                    )
                    args = (root / "command").read_text().split()
                    self.assertIn("ci-linting", args)
                    self.assertIn("up", args)
                    self.assertEqual("--build" in args, command == "dcpub")
                    (root / "after").unlink()

    def test_log_before_removal(self):
        """Verify private log storage, data retention and failure safety.

        :returns: None.
        :rtype: None
        :raises AssertionError: Cleanup loses a log or removes protected data.
        :raises OSError: The fixture cannot read or remove its log.
        """
        # 1. Supply a stopped service owned by the current invocation.
        uid = "b" * 64
        record = json.dumps(
            [
                {
                    "Id": uid,
                    "State": {"Status": "exited"},
                    "Config": {
                        "Labels": {
                            MODULE["RUN_LABEL"]: "own",
                            "com.docker.compose.project.working_dir": str(Path.cwd()),
                            "com.docker.compose.service": "ci-docs",
                        }
                    },
                    "Mounts": [],
                    "HostConfig": {"RestartPolicy": {"Name": "no"}},
                }
            ]
        )
        with tempfile.TemporaryDirectory() as directory, patch.object(
            Path, "home", return_value=Path(directory)
        ):
            # 2. A writable layer or failed log capture prevents removal.
            runner = self.client.run
            runner.side_effect = [uid, record, "A /data"]
            self.cleanup.finish([], "own")
            self.client.save_logs.assert_not_called()
            runner.side_effect = [uid, record, "", record, "", ""]
            self.client.save_logs.side_effect = lambda _, stream: stream.write(b"test")
            self.cleanup.finish([], "own")
            (log,) = Path(directory).rglob("*.log")
            self.assertEqual(log.read_bytes(), b"test")
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            runner.assert_called_with("container", "rm", uid)
            # 3. Keep the container when logging fails.
            log.unlink()
            runner.reset_mock()
            runner.side_effect = [uid, record, ""]
            self.client.save_logs.side_effect = OSError
            with self.assertRaises(OSError):
                self.cleanup.finish([], "own")
            self.assertFalse(any("rm" in c.args for c in runner.call_args_list))

    def test_engine_change(self):
        """Never apply a prior engine's baseline to a different engine."""
        # 1. Both a switched context and a replaced engine prevent removal.
        for engine in (None, "replacement"):
            self.client.local_engine.return_value = engine
            self.cleanup.after("run:" + json.dumps(["original", []]))
            self.client.run.assert_not_called()

    def test_round_trip(self):
        """Verify the same engine and the original IDs survive both phases."""
        # 1. An existing container is already present before the task starts.
        uid = "a" * 64
        self.client.local_engine.return_value = "engine"
        self.client.run.side_effect = ["", uid, uid, ""]
        baseline = self.cleanup.before()
        # 2. Preserve the pre-existing container and repeat expiry after exit.
        self.cleanup.after(baseline)
        calls = [call.args[:2] for call in self.client.run.call_args_list]
        self.assertEqual(
            calls, [("image", "ls"), ("ps", "-aq"), ("ps", "-aq"), ("image", "ls")]
        )

    def test_image_references(self):
        """Check all container references before removing only the expired image."""
        # 1. Give both images the same age, with one held by a stopped task.
        created = datetime.now(timezone.utc) - 2 * MODULE["RETENTION"]
        runner = self.client.run

        def response(*args):
            """Return Docker fixture output for the requested inventory operation."""
            # 1. Resolve each inspected ID independently of set order.
            if args[:2] == ("image", "ls"):
                return "held unused"
            if args[:2] == ("image", "inspect"):
                return json.dumps(
                    [{"Id": args[-1], "Created": created.isoformat(), "Config": {}}]
                )
            if args[0] == "ps":
                return "stopped"
            if args[:2] == ("container", "inspect"):
                return "held"
            return ""

        runner.side_effect = response
        # 2. Confirm non-cascading removal and no additional Docker writes.
        self.cleanup.expire_images()
        removed = [call.args for call in runner.call_args_list if "rm" in call.args]
        self.assertEqual(removed, [("image", "rm", "--no-prune", "unused")])

    def test_hooks(self):
        """Exercise foreground cleanup and validate other operations in both shells.

        :returns: None.
        :rtype: None
        :raises AssertionError: A helper runs cleanup for the wrong operation or changes
            the Compose exit status.
        """
        # 1. Capture the order using isolated executables and an empty home.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            helper = root / "dotfiles/src/bash/compose_cleanup.py"
            helper.parent.mkdir(parents=True)
            shutil.copy2(SOURCE.parents[1] / "Makefile", root / "dotfiles/Makefile")
            (root / "Makefile").write_text("$(error The checkout Makefile ran)\n")
            helper.write_text(
                "import sys\nwith open('order','a') as log: print(sys.argv[1], file=log)\n"
                "print('run:snapshot')\n"
            )
            binary = root / "docker"
            binary.write_text(
                '#!/bin/sh\nif [ "$4" = config ]; then echo config >>order; echo test; exit 0; fi\n'
                'echo "task" >>order\nexit "$RESULT"\n'
            )
            binary.chmod(0o755)
            # 2. Verify cleanup order despite an inherited Makefile and dry-run option.
            for shell in ("bash", "zsh"):
                if not shutil.which(shell):
                    continue
                foreground = ["before", "config", "task", "after"]
                for command, code, expected in (
                    ("dcpu test", 0, foreground),
                    ("dcpub test", 47, foreground),
                    ("dcpd test", 0, ["task"]),
                    ("dcpb test", 0, ["task"]),
                    ("dcpud test", 0, ["task"]),
                    ("dcpu test obsolete", 2, []),
                ):
                    env = dict(
                        os.environ,
                        HOME=folder,
                        PATH=folder + os.pathsep + os.environ["PATH"],
                        RESULT=str(code),
                        DOCKER_HOST="",
                        MAKEFLAGS="-n",
                        MAKEFILES=str(root / "Makefile"),
                    )
                    log = root / "order"
                    log.write_text("")
                    result = subprocess.run(
                        [
                            shell,
                            "-c",
                            '. "$1"; ' + command,
                            "test",
                            str(SOURCE / "functions"),
                        ],
                        cwd=root,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertEqual(log.read_text().splitlines(), expected, shell)
