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


class InstalledDistribution:
    """Create a local production branch and run the public installer for each shell."""

    def __init__(self, directory):
        """Install the release manifest in a disposable home.

        :param directory: Empty fixture directory that also holds the local Git origin.
        :type directory: pathlib.Path
        :returns: None.
        :rtype: None
        :raises subprocess.CalledProcessError: A distribution or install command failed.
        :raises OSError: The fixture cannot copy the manifest or launch an installer.
        """
        # 1. Build the same tree the release manifest publishes.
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
        # 2. Keep every clone and update within the fixture's own Git origin.
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "USER": "fixture",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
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
        # 3. Preserve the startup files written by the actual installer.
        self.shells = [shell for shell in ("bash", "zsh") if shutil.which(shell)]
        for shell in self.shells:
            (self.home / ("." + shell + "rc")).touch()
            subprocess.run(
                ["bash", "install", shell],
                cwd=self.home / "dotfiles",
                env=env,
                check=True,
                capture_output=True,
            )

    def provision(self, home):
        """Give each test identity an independent copy of the clean installation.

        :param home: New private fixture home for a client or the host.
        :type home: pathlib.Path
        :returns: None.
        :rtype: None
        :raises OSError: The destination exists or the fixture cannot copy the installation.
        """
        # 1. Include the installed shell startup files and their local update origin.
        shutil.copytree(self.home, home)


class Fixture(unittest.TestCase):
    """Use separate homes, signing keys and shell processes, without AWS."""

    @classmethod
    def setUpClass(cls):
        """Build a shared release fixture and register its cleanup after this suite.

        :returns: None.
        :rtype: None
        :raises subprocess.CalledProcessError: The disposable distribution fails to install.
        """
        # 1. Create the distribution once, then isolate each test's mutable copy.
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.distribution = InstalledDistribution(Path(temp.name).resolve())

    def setUp(self):
        """Install distribution files and provision test-only Ed25519 keys.

        :returns: None.
        :rtype: None
        :raises AssertionError: A listener already owns the test account's socket.
        :raises subprocess.CalledProcessError: OpenSSH cannot create a test key.
        """
        # 1. Create an unrelated checkout with a conflicting operator registration.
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
        # 2. Refuse to contact an existing service on this account.
        self.address = Path("/tmp") / ("eci-dcpu-" + str(os.getuid())) / "service.sock"
        if self.address.exists():
            self.fail("Existing listener. Run tests on an isolated account.")
        self.homes = {}
        self.policy = {
            "operators": {},
            "providers": {"demo": {"sha256": hashlib.sha256(PROVIDER).hexdigest()}},
        }
        # 3. Provision independent homes and keys. Only listed clients receive grants.
        for actor in ("host", "alice", "bob", "unknown"):
            home = self.homes[actor] = root / actor
            self.distribution.provision(home)
            folder = home / ".eci-operator"
            folder.mkdir(mode=0o700, parents=True)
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
        # 4. Pin the allowed provider bytes before starting any listener.
        self.write(self.folder / "demo.py", PROVIDER)
        self.publish()

    @staticmethod
    def write(path, content):
        """Set private modes even when test runners use a permissive umask.

        :param path: Destination policy or provider file.
        :type path: pathlib.Path
        :param content: Exact bytes to publish.
        :type content: bytes
        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot write or protect the file.
        """
        # 1. Match the owner's private-file contract after writing fixture bytes.
        path.write_bytes(content)
        path.chmod(0o600)

    def publish(self):
        """Publish the current synthetic access policy.

        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot replace its policy file.
        """
        # 1. Persist the current grants before the next signed request.
        self.write(self.folder / "policy.json", json.dumps(self.policy).encode())

    def command(self, actor, *args, shell="bash"):
        """Start a fresh shell outside the distribution with a hostile local task.

        :param actor: Identity whose installed startup file to source.
        :type actor: str
        :param args: Arguments following the public operator command.
        :type args: tuple[str, ...]
        :param shell: Shell executable. The fixture uses Bash by default.
        :type shell: str
        :returns: Running child with stdout and stderr available to the caller.
        :rtype: subprocess.Popen
        :raises OSError: The requested shell cannot start.
        """
        # 1. Source the installed startup file and forward arguments without shell evaluation.
        return subprocess.Popen(
            [
                shell,
                "-c",
                '. "$1" >/dev/null; shift; dcpu operator "$@"',
                "test",
                str(self.homes[actor] / ("." + shell + "rc")),
                *args,
            ],
            cwd=self.cwd,
            env={
                "HOME": str(self.homes[actor]),
                "PATH": "/usr/bin:/bin",
                "AWS_PROFILE": "forbidden",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def start(self):
        """Start a single idle listener, then register teardown.

        :returns: None.
        :rtype: None
        :raises AssertionError: The listener fails to start cleanly or starts work on its own.
        """
        # 1. Exercise the public start command from the unrelated directory.
        self.server = self.command(
            "host", "start", shell="zsh" if shutil.which("zsh") else "bash"
        )
        self.addCleanup(self.stop, self.server)
        # 2. Wait for readiness and confirm startup has no job side effects.
        line = self.server.stdout.readline().strip()
        if not line:
            self.fail(self.server.stderr.read())
        self.assertEqual(line, "Operator listening")
        self.assertFalse(list(self.folder.glob("*.runs")))

    @staticmethod
    def stop(process):
        """Stop only this fixture's foreground listener.

        :param process: Listener and independent process group created by this test.
        :type process: subprocess.Popen
        :returns: None.
        :rtype: None
        :raises subprocess.TimeoutExpired: The listener failed to exit.
        """
        # 1. Interrupt the listener's process group and reap it within the test deadline.
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
        process.communicate(timeout=5)

    def call(self, actor, verb, job, success=True):
        """Assert status and preserve only permitted response JSON.

        :param actor: Client identity and owner of its signing key.
        :type actor: str
        :param verb: Public operation to request.
        :type verb: str
        :param job: Target job name.
        :type job: str
        :param success: Expect a zero exit status by default. Pass False for denial.
        :type success: bool
        :returns: Decoded success response or None after an expected denial.
        :rtype: object
        :raises AssertionError: The response violates the expected access or disclosure rules.
        :raises subprocess.TimeoutExpired: The client does not exit within the test window.
        """
        # 1. Collect the shell result and check the public error boundary.
        child = self.command(actor, verb, actor, "demo", job)
        output, error = child.communicate(timeout=12)
        self.assertEqual(child.returncode == 0, success, (output, error))
        self.assertNotIn("PRIVATE ERROR", output + error)
        # 2. Decode authorized data and require empty stdout for a denial.
        if success:
            return json.loads(output)
        self.assertFalse(output)

    def wait(self, actor, job, expected):
        """Poll the signed status endpoint until a deterministic state transition.

        :param actor: Authorized client polling its own work.
        :type actor: str
        :param job: Name of the submitted job.
        :type job: str
        :param expected: Execution state that ends the wait.
        :type expected: str
        :returns: None.
        :rtype: None
        :raises AssertionError: The worker failed to reach that state in time.
        """
        # 1. Bound retries so a failed worker produces a useful test failure.
        for _ in range(20):
            if self.call(actor, "status", job)["execution"] == expected:
                return
            time.sleep(0.05)
        self.fail(expected)

    def check_successive(self):
        """Two identities work independently with no session relay or restart.

        :returns: None.
        :rtype: None
        :raises AssertionError: A job repeats, crosses identities or bypasses installed
            dispatch.
        """
        # 1. Run one job per identity against the same service.
        for actor in ("alice", "bob"):
            name = actor + "-one"
            self.assertEqual(self.call(actor, "check", name), "check")
            self.assertFalse((self.folder / ("demo." + name + ".claim")).exists())
            self.call(actor, "submit", name)
            self.wait(actor, name, "finished")
            self.assertEqual(self.call(actor, "result", name), "permitted")
            self.call(actor, "submit", name, False)
            self.call(actor, "recover", name, False)
        # 2. Verify isolation across identities and precedence over the working directory.
        self.call("alice", "result", "bob-one", False)
        self.assertFalse((self.cwd / "intercepted").exists())

    def check_denials_and_recovery(self):
        """Reject unapproved work and recover only the same execution.

        :returns: None.
        :rtype: None
        :raises AssertionError: An invalid request succeeds or recovery changes the run or
            deadline.
        """
        # 1. Reject unknown or unauthorized jobs before creating work.
        for name in ("../bad", "alice-denied", "alice-;id", "bob-one"):
            self.call("alice", "submit", name, False)
        self.call("unknown", "status", "unknown-one", False)
        # 2. Recover an interrupted attempt under the original run and deadline.
        self.call("alice", "submit", "alice-fail")
        self.wait("alice", "alice-fail", "reconcile")
        self.call("alice", "submit", "alice-fail", False)
        self.call("alice", "recover", "alice-fail")
        self.wait("alice", "alice-fail", "finished")
        runs = (self.folder / "alice-fail.runs").read_text().splitlines()
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0], runs[1])
        # 3. Reload expiration and revocation on subsequent requests.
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
        """Provide the signed client fixture and actual listener.

        :returns: None.
        :rtype: None
        :raises AssertionError: The account already has a listener or startup fails.
        """
        # 1. Prepare the installed clients before starting the service.
        super().setUp()
        self.start()

    def test_replay(self):
        """Resend a valid signature against an independent challenge.

        :returns: None.
        :rtype: None
        :raises AssertionError: The listener rejects the original proof or accepts its replay.
        """
        # 1. Keep the request fixed and reconnect to obtain distinct challenges.
        request = ["status", "alice", "demo", "alice-one"]
        for first in (True, False):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(5)
                sock.connect(str(self.address))
                with sock.makefile("rb") as stream:
                    nonce = stream.readline().decode().strip()
                    # 1.1 Sign the first challenge and reuse that signature for the second.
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
        """Load a new isolated handler against the temporary policy.

        Temporarily restrict the process umask and restore it during test cleanup.

        :returns: None.
        :rtype: None
        :raises ImportError: The fixture cannot load the operator module.
        """
        # 1. Give the in-memory transport the same private configuration as a real server.
        super().setUp()
        spec = importlib.util.spec_from_file_location(
            "operator_service", ROOT / "src/bash/operator_service.py"
        )
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        # 2. Bind this service instance to its own host and result directory.
        self.operator = self.api.Operator(self.homes["host"])
        self.addCleanup(os.umask, os.umask(0o077))

    def exchange(self, request, signer, proof=None):
        """Sign the actual challenge and send exactly one in-memory request.

        :param request: Verb, actor, application and job in wire order.
        :type request: list[str]
        :param signer: Fixture identity that holds the signing key.
        :type signer: str
        :param proof: Earlier signature to replay. By default, sign the new challenge.
        :type proof: str or None
        :returns: Response object and signature used for this exchange.
        :rtype: tuple[dict, str]
        :raises ValueError: The handler fails to return a decodable JSON reply.
        """
        # 1. Connect the real signing and verification paths through memory streams.
        wire = io.BytesIO()
        reader = Mock()

        def reply(limit):
            """Sign the issued challenge or replay an earlier proof.

            :param limit: Maximum line size accepted by the handler.
            :type limit: int
            :returns: One bounded JSON request line.
            :rtype: bytes
            :raises subprocess.CalledProcessError: OpenSSH cannot sign the original challenge.
            """
            nonlocal proof
            # 1. Sign the server's issued challenge once and respect the reader's bound.
            nonce = wire.getvalue().decode().strip()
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
            return (json.dumps([request, proof]).encode() + b"\n")[:limit]

        # 2. Run one complete exchange and retain its proof for replay tests.
        reader.readline.side_effect = reply
        self.operator.handle(reader, wire, Mock())
        return json.loads(wire.getvalue().splitlines()[1]), proof

    def call(self, actor, verb, job, success=True):
        """Assert the signed request outcome and redact failed responses.

        :param actor: Identity that signs the request.
        :type actor: str
        :param verb: Requested operation.
        :type verb: str
        :param job: Requested job name.
        :type job: str
        :param success: Expect approval by default. Pass False to verify denial.
        :type success: bool
        :returns: Permitted data, or None for a verified denial.
        :rtype: object
        :raises AssertionError: The response violates the expected access or disclosure rules.
        """
        # 1. Exercise authentication and require an opaque response on denial.
        response, _ = self.exchange([verb, actor, "demo", job], actor)
        self.assertEqual(response["ok"], success, (actor, verb, job))
        if success:
            return response["data"]
        self.assertEqual(response, {"ok": False})

    def test_forgery_replay_and_mutation(self):
        """Deny changed identities, repeated proofs and changed provider bytes.

        :returns: None.
        :rtype: None
        :raises AssertionError: The operator accepts a forgery, replay or altered provider.
        """
        # 1. Reject a different signer and a previously accepted proof.
        request = ["status", "alice", "demo", "alice-one"]
        self.assertFalse(self.exchange(request, "bob")[0]["ok"])
        response, proof = self.exchange(request, "alice")
        self.assertTrue(response["ok"])
        self.assertFalse(self.exchange(request, "alice", proof)[0]["ok"])
        # 2. Change provider bytes after authorization and require a denial.
        self.write(self.folder / "demo.py", PROVIDER + b"\n")
        self.call("alice", "status", "alice-one", False)

    def test_installed_dispatch(self):
        """Check both installed shells from an unrelated, conflicting checkout.

        :returns: None.
        :rtype: None
        :raises AssertionError: A shell runs a local task or accepts the invalid operation.
        """
        # 1. Invoke each installed startup file and check which command receives the request.
        for shell in self.distribution.shells:
            with self.subTest(shell=shell):
                process = self.command("alice", "bogus", shell=shell)
                out, err = process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0)
                self.assertIn("request denied", err)
                self.assertFalse((self.cwd / "intercepted").exists())

    def test_interrupted_and_expired(self):
        """A crash before acknowledgement retains a single nonrenewable claim.

        :returns: None.
        :rtype: None
        :raises AssertionError: A failed start loses the claim or permits late recovery.
        """
        # 1. Interrupt worker startup after the server claims the job.
        api = self.api
        with patch.object(api.threading.Thread, "start", side_effect=OSError):
            self.call("alice", "submit", "alice-interrupted", False)
        self.call("alice", "submit", "alice-interrupted", False)
        self.wait("alice", "alice-interrupted", "reconcile")
        claim = self.folder / "demo.alice-interrupted.claim"
        record = json.loads(claim.read_text())
        # 2. Expire the original deadline and require recovery to stop.
        record["deadline"] = 1
        claim.write_text(json.dumps(record))
        self.call("alice", "recover", "alice-interrupted", False)

    def test_host_environment(self):
        """Reject provider grants that replace host paths or forward AWS credentials.

        :returns: None.
        :rtype: None
        :raises AssertionError: An unsafe grant succeeds or the corrected grant fails.
        """
        # 1. Exercise the real signed status route with forbidden environment grants.
        for name in ("HOME", "PATH", "AWS_PROFILE"):
            with self.subTest(name=name):
                self.operator.environment = {name: "untrusted"}
                self.policy["providers"]["demo"]["environment"] = [name]
                self.publish()
                self.call("alice", "status", "alice-one", False)
        # 2. Removing the grant restores access without restarting the service.
        self.policy["providers"]["demo"]["environment"] = []
        self.publish()
        self.call("alice", "status", "alice-one")

    def test_independent_registries(self):
        """A restarted listener sees durable claims and owns none of the old workers.

        :returns: None.
        :rtype: None
        :raises AssertionError: A fresh registry inherits active ownership or permits a
            duplicate.
        """
        # 1. Hold a claimed job between acceptance and the worker's first state change.
        with patch.object(self.api.threading, "Thread") as thread:
            self.call("alice", "submit", "alice-pending")
            worker = thread.call_args.kwargs["args"][0]
            self.addCleanup(worker.close)
        self.assertEqual(
            self.call("alice", "status", "alice-pending")["execution"], "active"
        )
        # 2. Open the same home through a new service and require reconciliation.
        self.operator = self.api.Operator(self.homes["host"])
        self.assertEqual(
            self.call("alice", "status", "alice-pending")["execution"], "reconcile"
        )
        self.call("alice", "submit", "alice-pending", False)

    def test_protected_results(self):
        """Transfer an authorized file and reject truncation and traversal.

        :returns: None.
        :rtype: None
        :raises AssertionError: File contents change or unsafe transfers succeed.
        """
        # 1. Publish a verified artifact under the run that owns it.
        run = "run"
        folder = self.folder / "demo" / "runs" / run
        folder.mkdir(parents=True)
        data = b"review evidence"
        (folder / "health.html").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        job = Mock(key=("demo", "alice-one"), record={"run": run})
        # 2. Round-trip the bytes through the result manifest.
        wire = io.BytesIO()
        self.operator.artifacts.send(wire, job, {"artifacts": {"health.html": digest}})
        wire.seek(0)
        manifest = json.loads(wire.readline())["files"]
        output = self.operator.artifacts.receive(wire, manifest)
        self.assertEqual((Path(output) / "health.html").read_bytes(), data)
        # 3. Refuse incomplete, modified or out-of-directory transfers.
        for bad in (b"short", b"x" * len(data)):
            with self.assertRaises(ValueError):
                self.operator.artifacts.receive(io.BytesIO(bad), manifest)
        with self.assertRaises(PermissionError):
            self.operator.artifacts.send(
                wire, job, {"artifacts": {"../secret": digest}}
            )
