"""Exercise housekeeping without touching a live Docker engine."""

import json
import os
import runpy
import shutil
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
        for tags in (["x", "y"], ["backup"], ["production"], ["rollback"]):
            self.assertFalse(eligible(dict(image, RepoTags=tags), set(), cutoff))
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
        """Check profile ownership without a repository label or file edits."""
        # 1. Provide a real Compose input path and simulate the resolved model.
        task = "ci-testing"
        self.client.context = MODULE["CONTEXT"]
        self.client.run.return_value = ""
        model = {"name": "fixture", "services": {task: {}}}
        with tempfile.TemporaryDirectory() as directory:
            self.cleanup.directory = Path(directory)
            source = self.cleanup.directory / "compose.yaml"
            source.touch()

            def render(args):
                """Return the fixture model with the supplied override applied."""
                # 1. Load only the private label file supplied to Compose.
                result = json.loads(json.dumps(model))
                if "-f" in args:
                    overlay = Path(args[args.index("config") - 1])
                    result.update(json.loads(overlay.read_text()))
                return json.dumps(result)

            # 2. Confirm build dispatch, status propagation and override removal.
            with patch.dict(os.environ, {"COMPOSE_FILE": str(source)}), patch(
                "subprocess.check_output", side_effect=render
            ), patch("subprocess.call", return_value=47) as call:
                self.assertEqual(self.cleanup.profile(task, "up-build", "own"), 47)
                args = call.call_args.args[0]
                self.assertEqual(args[-2:], ["up", "--build"])
                self.assertIn("-f", args)
                self.assertFalse(Path(args[-3]).exists())
                self.assertEqual(source.read_text(), "")
                # 3. Leave a pre-existing service on its original configuration.
                self.client.run.return_value = "existing"
                self.cleanup.profile(task, "up", "own")
                self.assertNotIn("-f", call.call_args.args[0])

    def test_log_before_removal(self):
        """Verify private log storage, data retention and failure safety."""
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
        """Exercise success, failure and health bypass in both supported shells."""
        # 1. Capture the order using isolated executables and an empty home.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            helper = root / "dotfiles/src/bash/compose_cleanup.py"
            helper.parent.mkdir(parents=True)
            helper.write_text(
                "import sys\nwith open('order','a') as log: print(sys.argv[1], file=log)\n"
                "print('run:snapshot')\n"
            )
            binary = root / "docker"
            binary.write_text('#!/bin/sh\necho "task" >>order\nexit "$RESULT"\n')
            binary.chmod(0o755)
            # 2. Confirm the task determines the status and only managed calls clean.
            for shell in ("bash", "zsh"):
                if not shutil.which(shell):
                    continue
                for command, code in (
                    ("dcpu test", 0),
                    ("dcpub test", 47),
                    ("dcpu release-health", 0),
                ):
                    env = dict(
                        os.environ,
                        HOME=folder,
                        PATH=folder + os.pathsep + os.environ["PATH"],
                        RESULT=str(code),
                        DOCKER_HOST="",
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
                    expected = (
                        ["task"] if "health" in command else ["before", "task", "after"]
                    )
                    self.assertEqual(log.read_text().splitlines(), expected, shell)
