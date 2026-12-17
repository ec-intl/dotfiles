"""Run installed shell clients against an isolated, signed local service."""

import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = b"""
import json, os, sys, time
from pathlib import Path
verb, actor, name, claim = sys.argv[1:]
assert 'AWS_PROFILE' not in os.environ
assert name.startswith(actor + '-') and name != actor + '-denied'
plan = {'minutes': 2, 'digest': 'a' * 64}
if verb.startswith('authorize-'):
    print(json.dumps(plan))
elif verb in ('submit','recover'):
    record = json.loads(claim)
    assert record['plan'] == plan
    with open(name + '.runs', 'a') as stream:
        print(record['run'], record['deadline'], file=stream)
    if name.endswith('-fail') and verb == 'submit':
        sys.exit('PRIVATE ERROR')
    Path(name + '.data').write_text('permitted')
    print('{}')
elif verb == 'result':
    print(json.dumps(Path(name + '.data').read_text()))
else:
    print(json.dumps(verb))
"""


class Fixture(unittest.TestCase):
    """Use separate homes, signing keys and shell processes, without AWS."""

    def setUp(self):
        """Install distribution files and provision test-only Ed25519 keys."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.cwd = root / "unrelated"
        self.cwd.mkdir()
        registry = self.cwd / ".eci"
        registry.mkdir()
        (registry / "compose-tasks").write_text("operator\n")
        handler = registry / "compose-task"
        handler.write_text("#!/bin/sh\ntouch intercepted\n")
        handler.chmod(0o755)
        self.address = Path("/tmp") / ("eci-dcpu-" + str(os.getuid())) / "service.sock"
        if self.address.exists():
            self.fail("Existing listener. Run tests on an isolated account.")
        self.homes = {}
        self.policy = {
            "operators": {},
            "providers": {"demo": {"sha256": hashlib.sha256(PROVIDER).hexdigest()}},
        }
        for actor in ("host", "alice", "bob", "unknown"):
            home = self.homes[actor] = root / actor
            folder = home / ".eci-operator"
            folder.mkdir(mode=0o700, parents=True)
            shutil.copytree(ROOT / "src", home / "dotfiles/src")
            if actor == "host":
                self.folder = folder
                continue
            (home / ".ssh").mkdir(mode=0o700)
            key = home / ".ssh" / ("eci-" + actor)
            subprocess.run(
                [
                    "/usr/bin/ssh-keygen",
                    "-q",
                    "-t",
                    "ed25519",
                    "-N",
                    "",
                    "-f",
                    str(key),
                ],
                check=True,
            )
            self.write(folder / "host.uid", str(os.getuid()).encode())
            if actor != "unknown":
                self.policy["operators"][actor] = {
                    "key": " ".join(key.with_suffix(".pub").read_text().split()[:2]),
                    "expires": int(time.time()) + 300,
                    "apps": {
                        "demo": ["check", "status", "submit", "result", "recover"]
                    },
                }
        self.write(self.folder / "demo.py", PROVIDER)
        self.publish()

    @staticmethod
    def write(path, content):
        """Set private modes even when test runners use a permissive umask."""
        path.write_bytes(content)
        path.chmod(0o600)

    def publish(self):
        """Publish the current synthetic access policy."""
        self.write(self.folder / "policy.json", json.dumps(self.policy).encode())

    def command(self, actor, *args, shell="bash"):
        """Start a fresh shell outside the distribution with a hostile local task."""
        return subprocess.Popen(
            [
                shell,
                "-c",
                '. "$HOME/dotfiles/src/bash/functions" >/dev/null; dcpu operator "$@"',
                "test",
                *args,
            ],
            cwd=self.cwd,
            env={
                "HOME": str(self.homes[actor]),
                "PATH": "/usr/bin:/bin",
                "AWS_PROFILE": "forbidden",
            },
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def start(self):
        """Start a single idle listener, then register teardown."""
        self.server = self.command(
            "host", "start", shell="zsh" if shutil.which("zsh") else "bash"
        )
        self.addCleanup(self.stop, self.server)
        line = self.server.stdout.readline().strip()
        if not line:
            self.fail(self.server.stderr.read())
        self.assertEqual(line, "Operator listening")
        self.assertFalse(list(self.folder.glob("*.runs")))

    @staticmethod
    def stop(process):
        """Stop only this fixture's foreground listener."""
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
        process.communicate(timeout=5)

    def call(self, actor, verb, job, success=True):
        """Assert status and preserve only permitted response JSON."""
        child = self.command(actor, verb, actor, "demo", job)
        output, error = child.communicate(timeout=12)
        self.assertEqual(child.returncode == 0, success, (output, error))
        self.assertNotIn("PRIVATE ERROR", output + error)
        if success:
            return json.loads(output)
        self.assertFalse(output)

    def wait(self, actor, job, expected):
        """Poll the signed status endpoint until a deterministic state transition."""
        for _ in range(20):
            if self.call(actor, "status", job)["execution"] == expected:
                return
            time.sleep(0.05)
        self.fail(expected)

    def check_successive(self):
        """Two identities work independently with no session relay or restart."""
        for actor in ("alice", "bob"):
            name = actor + "-one"
            self.assertEqual(self.call(actor, "check", name), "check")
            self.assertFalse((self.folder / ("demo." + name + ".claim")).exists())
            self.call(actor, "submit", name)
            self.wait(actor, name, "finished")
            self.assertEqual(self.call(actor, "result", name), "permitted")
            self.call(actor, "submit", name, False)
            self.call(actor, "recover", name, False)
        self.call("alice", "result", "bob-one", False)
        self.assertFalse((self.cwd / "intercepted").exists())

    def check_denials_and_recovery(self):
        """Reject unapproved work and recover only the same execution."""
        for name in ("../bad", "alice-denied", "alice-;id", "bob-one"):
            self.call("alice", "submit", name, False)
        self.call("unknown", "status", "unknown-one", False)
        self.call("alice", "submit", "alice-fail")
        self.wait("alice", "alice-fail", "reconcile")
        self.call("alice", "submit", "alice-fail", False)
        self.call("alice", "recover", "alice-fail")
        self.wait("alice", "alice-fail", "finished")
        runs = (self.folder / "alice-fail.runs").read_text().splitlines()
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0], runs[1])
        self.policy["operators"]["alice"]["expires"] = 0
        del self.policy["operators"]["bob"]
        self.publish()
        self.call("alice", "result", "alice-fail", False)
        self.call("bob", "status", "bob-one", False)


class InstalledOperator(Fixture):
    """Exercise the real listener with independent clients on an isolated host."""

    test_successive = Fixture.check_successive
    test_denials_and_recovery = Fixture.check_denials_and_recovery

    def setUp(self):
        """Provide the signed client fixture and actual listener."""
        super().setUp()
        self.start()

    def test_replay(self):
        """Resend a valid signature against an independent challenge."""
        request = ["status", "alice", "demo", "alice-one"]
        for first in (True, False):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(5)
                sock.connect(str(self.address))
                with sock.makefile("rb") as stream:
                    nonce = stream.readline().decode().strip()
                    if first:
                        proof = subprocess.check_output(
                            [
                                "/usr/bin/ssh-keygen",
                                "-Y",
                                "sign",
                                "-f",
                                str(self.homes["alice"] / ".ssh/eci-alice"),
                                "-n",
                                "eci.dcpu.operator.v1",
                            ],
                            input=json.dumps(
                                [nonce, request], separators=(",", ":")
                            ).encode(),
                            stderr=subprocess.DEVNULL,
                        )
                    sock.sendall(
                        json.dumps([request, base64.b64encode(proof).decode()]).encode()
                        + b"\n"
                    )
                    self.assertEqual(json.loads(stream.readline())["ok"], first)


class OfflineOperator(Fixture):
    """Use real Ed25519 proofs and provider processes without a socket bind."""

    test_successive = Fixture.check_successive
    test_denials_and_recovery = Fixture.check_denials_and_recovery

    def setUp(self):
        """Load a new isolated handler against the temporary policy."""
        super().setUp()
        spec = importlib.util.spec_from_file_location(
            "operator_service", ROOT / "src/bash/operator_service.py"
        )
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.api.ROOT = self.folder
        self.api.HOME = self.homes["host"]
        self.addCleanup(os.umask, os.umask(0o077))

    def exchange(self, request, signer, proof=None):
        """Sign the actual challenge and send exactly one in-memory request."""
        handler = self.api.Handler.__new__(self.api.Handler)
        handler.connection = Mock()
        handler.wfile = io.BytesIO()
        handler.rfile = Mock()

        def reply(limit):
            """Sign the issued challenge or replay an earlier proof."""
            nonlocal proof
            nonce = handler.wfile.getvalue().decode().strip()
            if proof is None:
                signature = subprocess.check_output(
                    [
                        "/usr/bin/ssh-keygen",
                        "-Y",
                        "sign",
                        "-f",
                        str(self.homes[signer] / ".ssh" / ("eci-" + signer)),
                        "-n",
                        "eci.dcpu.operator.v1",
                    ],
                    input=json.dumps([nonce, request], separators=(",", ":")).encode(),
                    stderr=subprocess.DEVNULL,
                )
                proof = base64.b64encode(signature).decode()
            return json.dumps([request, proof]).encode() + b"\n"

        handler.rfile.readline.side_effect = reply
        handler.handle()
        return json.loads(handler.wfile.getvalue().splitlines()[1]), proof

    def call(self, actor, verb, job, success=True):
        """Assert the signed request outcome and redact failed responses."""
        response, _ = self.exchange([verb, actor, "demo", job], actor)
        self.assertEqual(response["ok"], success, (actor, verb, job))
        if success:
            return response["data"]
        self.assertEqual(response, {"ok": False})

    def test_forgery_replay_and_mutation(self):
        """Deny changed identities, repeated proofs and changed provider bytes."""
        request = ["status", "alice", "demo", "alice-one"]
        self.assertFalse(self.exchange(request, "bob")[0]["ok"])
        response, proof = self.exchange(request, "alice")
        self.assertTrue(response["ok"])
        self.assertFalse(self.exchange(request, "alice", proof)[0]["ok"])
        self.write(self.folder / "demo.py", PROVIDER + b"\n")
        self.call("alice", "status", "alice-one", False)

    def test_installed_dispatch(self):
        """Check both installed shells from an unrelated, conflicting checkout."""
        for shell in ("bash", "zsh"):
            if shutil.which(shell):
                process = self.command("alice", "bogus", shell=shell)
                out, err = process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0)
                self.assertIn("request denied", err)
                self.assertFalse((self.cwd / "intercepted").exists())

    def test_interrupted_and_expired(self):
        """A crash before acknowledgement retains a single nonrenewable claim."""
        api = self.api
        with patch.object(api.threading.Thread, "start", side_effect=OSError):
            self.call("alice", "submit", "alice-interrupted", False)
        self.call("alice", "submit", "alice-interrupted", False)
        self.wait("alice", "alice-interrupted", "reconcile")
        claim = self.folder / "demo.alice-interrupted.claim"
        record = json.loads(claim.read_text())
        record["deadline"] = 1
        claim.write_text(json.dumps(record))
        self.call("alice", "recover", "alice-interrupted", False)

    def test_protected_results(self):
        """Transfer an authorized file and reject truncation and traversal."""
        run = "run"
        folder = self.folder / "demo" / "runs" / run
        folder.mkdir(parents=True)
        data = b"review evidence"
        (folder / "health.html").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        job = Mock(key=("demo", "alice-one"), record={"run": run})
        wire = io.BytesIO()
        self.api.transfer(wire, job, {"artifacts": {"health.html": digest}})
        wire.seek(0)
        manifest = json.loads(wire.readline())["files"]
        output = self.api.receive(wire, manifest)
        self.assertEqual((Path(output) / "health.html").read_bytes(), data)
        for bad in (b"short", b"x" * len(data)):
            with self.assertRaises(ValueError):
                self.api.receive(io.BytesIO(bad), manifest)
        with self.assertRaises(PermissionError):
            self.api.transfer(wire, job, {"artifacts": {"../secret": digest}})

    def test_distribution(self):
        """Install both shells from a local production fixture and leave its tree."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {
                "HOME": tmp,
                "PATH": "/usr/bin:/bin",
                "USER": "fixture",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            }
            dist = home / "distribution"
            dist.mkdir()
            for name in (ROOT / "scripts/release-files.txt").read_text().splitlines():
                if not name or name.startswith("#"):
                    continue
                if (ROOT / name).is_dir():
                    shutil.copytree(ROOT / name, dist / name)
                else:
                    shutil.copy2(ROOT / name, dist / name)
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
                    "Local distribution fixture",
                ],
                ["git", "clone", str(dist), str(home / "dotfiles")],
            ):
                subprocess.run(
                    command, cwd=dist, env=env, check=True, capture_output=True
                )
            for shell in ("bash", "zsh"):
                if not shutil.which(shell):
                    continue
                rc = home / ("." + shell + "rc")
                rc.touch()
                subprocess.run(
                    ["bash", "install", shell],
                    cwd=home / "dotfiles",
                    env=env,
                    check=True,
                    capture_output=True,
                )
                result = subprocess.run(
                    [
                        shell,
                        "-c",
                        '. "$1" >/dev/null; pwd; dcpu operator invalid',
                        "test",
                        str(rc),
                    ],
                    cwd=self.cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    Path(result.stdout.strip()).resolve(), self.cwd.resolve()
                )
                self.assertIn("request denied", result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.cwd / "intercepted").exists())
