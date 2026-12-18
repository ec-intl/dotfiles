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
import sys
import tempfile
import threading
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


class Fixture(unittest.TestCase):
    """Use separate homes, signing keys and shell processes, without AWS."""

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
        """Install distribution files and provision test-only Ed25519 keys.

        :returns: None.
        :rtype: None
        :raises subprocess.CalledProcessError: OpenSSH cannot create a test key.
        """
        # 1. Register a conflicting operator task in the temporary working directory.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.cwd = root / "unrelated"
        self.cwd.mkdir()
        registry = self.cwd / ".eci"
        registry.mkdir()
        (registry / "compose-tasks").write_text("station-ec2\noperator\n")
        handler = registry / "compose-task"
        handler.write_text("#!/bin/sh\ntouch intercepted\n")
        handler.chmod(0o755)
        self.homes = {}
        self.policy = {
            "operators": {},
            "providers": {"demo": {"sha256": hashlib.sha256(PROVIDER).hexdigest()}},
        }
        # 2. Create separate client keys and grant access to Alice and Bob.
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
        # 3. Write the provider and its policy, including the provider's SHA-256 digest.
        self.write(self.folder / "demo.py", PROVIDER)
        self.publish()

    @staticmethod
    def write(path, content):
        """Set private modes even when test runners use a permissive umask.

        :param pathlib.Path path: The destination policy or provider file.
        :param bytes content: The exact bytes to publish.
        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot write or protect the file.
        """
        # 1. Write the bytes and restrict the file to owner read and write access.
        path.write_bytes(content)
        path.chmod(0o600)

    def publish(self):
        """Publish the current synthetic access policy.

        :returns: None.
        :rtype: None
        :raises OSError: The fixture cannot replace its policy file.
        """
        # 1. Write the current policy as private JSON in the host's operator directory.
        self.write(self.folder / "policy.json", json.dumps(self.policy).encode())

    def command(self, actor, *args, shell="bash"):
        """Start a fresh shell outside the distribution with a hostile local task.

        :param str actor: The account whose shell startup file the test loads.
        :param tuple[str, ...] args: The arguments following the public operator command.
        :param str shell: The shell executable. The fixture uses Bash by default.
        :returns: The running child process with stdout and stderr available to the caller.
        :rtype: subprocess.Popen
        :raises OSError: The requested shell cannot start.
        """
        # 1. Source the actor's startup file and pass the arguments to the installed command.
        return subprocess.Popen(
            [
                shell,
                "-c",
                '. "$1" >/dev/null; shift; eci-operator "$@"',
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
        # 1. Start the host listener from the unrelated working directory.
        self.server = self.command(
            "host", "start", shell="zsh" if shutil.which("zsh") else "bash"
        )
        self.addCleanup(self.stop, self.server)
        # 2. Check the listener's readiness message and the absence of provider run logs.
        line = self.server.stdout.readline().strip()
        if not line:
            self.fail(self.server.stderr.read())
        self.assertEqual(line, "Operator listening")
        self.assertFalse(list(self.folder.glob("*.runs")))

    @staticmethod
    def stop(process):
        """Stop only this fixture's foreground listener.

        :param subprocess.Popen process: The listener and independent process group created by
            this test.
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

        :param str actor: The client identity and owner of its signing key.
        :param str verb: The public operation to request.
        :param str job: The target job name.
        :param bool success: Expect a zero exit status by default. Pass False for denial.
        :returns: The decoded success response or None after an expected denial.
        :rtype: object
        :raises AssertionError: The response violates the expected access or disclosure rules.
        :raises subprocess.TimeoutExpired: The client does not exit within the test window.
        """
        # 1. Check the exit status and look for private provider diagnostics in both streams.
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

        :param str actor: The authorized client polling its own work.
        :param str job: The name of the submitted job.
        :param str expected: The execution state that ends the wait.
        :returns: None.
        :rtype: None
        :raises AssertionError: The worker failed to reach that state in time.
        """
        # 1. Poll the execution phase until it matches the expected value or the retries expire.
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
        # 2. Check the cross-identity denial and the conflicting task's marker file.
        self.call("alice", "result", "bob-one", False)
        self.assertFalse((self.cwd / "intercepted").exists())

    def check_denials_and_recovery(self):
        """Reject unapproved work and recover only the same execution.

        :returns: None.
        :rtype: None
        :raises AssertionError: An invalid request succeeds or recovery changes the run or
            deadline.
        """
        # 1. Submit invalid job names and request status with an unregistered identity.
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
        # 3. Repeat the signed requests after the policy expires or revokes the operator's grant.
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
        # 2. Stop the test if the account's listener socket already exists.
        self.address = Path("/tmp") / ("eci-dcpu-" + str(os.getuid())) / "service.sock"
        if self.address.exists():
            self.fail("Existing listener. Run tests on an isolated account.")
        self.start()

    def test_listener_interrupt_leaves_supervisor_running(self):
        """Interrupt the listener while the authorized provider waits for a fixture signal.

        :returns: None.
        :rtype: None
        :raises AssertionError: The provider fails to finish after the listener exits.
        :raises OSError: The fixture cannot publish the signal or inspect completion.
        """
        # 1. Make the provider wait after writing the run receipt and before producing results.
        code = PROVIDER.replace(
            b"    Path(name + '.data').write_text('permitted')",
            b"    while not Path('resume').exists(): time.sleep(0.02)\n"
            b"    Path(name + '.data').write_text('permitted')",
        )
        self.write(self.folder / "demo.py", code)
        self.policy["providers"]["demo"]["sha256"] = hashlib.sha256(code).hexdigest()
        self.publish()
        self.call("alice", "submit", "alice-one")
        started = self.folder / "alice-one.runs"
        state = self.folder / "demo.alice-one.state"
        # 2. Stop the listener's process group only after the provider starts.
        for _ in range(60):
            if started.exists():
                break
            time.sleep(0.05)
        self.assertTrue(started.is_file())
        self.stop(self.server)
        (self.folder / "resume").touch()
        # 3. Read the supervisor's durable completion and the provider's result after shutdown.
        for _ in range(60):
            if state.read_text() == "finished":
                break
            time.sleep(0.05)
        self.assertEqual(state.read_text(), "finished")
        self.assertEqual((self.folder / "alice-one.data").read_text(), "permitted")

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
        # 1. Load the service module alongside the fixture's installed client files.
        super().setUp()
        spec = importlib.util.spec_from_file_location(
            "operator_service", ROOT / "src/bash/operator_service.py"
        )
        self.api = importlib.util.module_from_spec(spec)
        # 1.1 Resolve PTColors from the installed environment, as the command does.
        runtime = self.homes["host"] / ".local/share/dcpu/operator/lib"
        packages = next(runtime.glob("python*/site-packages"))
        with patch.object(sys, "path", [str(packages), *sys.path]):
            spec.loader.exec_module(self.api)
        # 2. Create the operator under the fixture's host home and set a private file mask.
        self.operator = self.api.Operator(self.homes["host"])
        self.addCleanup(os.umask, os.umask(0o077))

    def exchange(self, request, signer, proof=None):
        """Sign the actual challenge and send exactly one in-memory request.

        :param list[str] request: The verb, actor, application and job in wire order.
        :param str signer: The fixture identity that holds the signing key.
        :param str or None proof: An earlier signature to replay. By default, sign the new
            challenge.
        :returns: The response object and signature used for this exchange.
        :rtype: tuple[dict, str]
        :raises ValueError: The handler fails to return a decodable JSON reply.
        """
        # 1. Capture the challenge and response bytes in memory.
        wire = io.BytesIO()
        reader = Mock()

        def reply(limit):
            """Sign the issued challenge or replay an earlier proof.

            :param int limit: The maximum line size accepted by the handler.
            :returns: One bounded JSON request line.
            :rtype: bytes
            :raises subprocess.CalledProcessError: OpenSSH cannot sign the original challenge.
            """
            nonlocal proof
            # 1. Sign the nonce and request once, then bound the encoded reply by the read limit.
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

        # 2. Pass the mock reader to the handler and return the decoded response and proof.
        reader.read1.side_effect = reply
        executable = self.homes["host"] / ".local/share/dcpu/operator/bin/python"
        with patch.object(sys, "executable", str(executable)):
            self.operator.handle(reader, wire, Mock())
        return json.loads(wire.getvalue().splitlines()[1]), proof

    def call(self, actor, verb, job, success=True):
        """Assert the signed request outcome and redact failed responses.

        :param str actor: The identity that signs the request.
        :param str verb: The requested operation.
        :param str job: The requested job name.
        :param bool success: Expect approval by default. Pass False to verify denial.
        :returns: The permitted data, or None for a verified denial.
        :rtype: object
        :raises AssertionError: The response violates the expected access or disclosure rules.
        """
        # 1. Compare the response with the expected outcome and check the denial payload.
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
        # 2. Append a newline to the pinned provider and repeat the status request.
        self.write(self.folder / "demo.py", PROVIDER + b"\n")
        self.call("alice", "status", "alice-one", False)

    def test_upgrade(self):
        """Check that a failed runtime setup leaves the existing shell configuration intact.

        :returns: None.
        :rtype: None
        :raises AssertionError: An update hides failure or loses the existing startup block.
        :raises OSError: The fixture cannot write the shell configuration or run the updater.
        """
        # 1. Remove only this account's interpreter link and prevent package downloads.
        home = self.homes["alice"]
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
        # 1. Give Alice an independent runtime whose interpreter points to a removed base.
        home = self.homes["alice"]
        local = home / ".local"
        local.unlink()
        runtime = local / "share/dcpu/operator"
        (runtime / "bin").mkdir(parents=True)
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

    def test_installed_messages(self):
        """Check the shell helpers outside the checkout with an isolated home.

        :returns: None.
        :rtype: None
        :raises AssertionError: The formatter changes the level or executes the message.
        :raises subprocess.CalledProcessError: The shell cannot load the installed module.
        :raises OSError: The shell cannot start.
        """
        # 1. Pass literal shell syntax through the installed helper as a single argument.
        home = self.homes["alice"]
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

    def test_client_stages(self):
        """Distinguish local failures from a lost reply and a listener denial.

        :returns: None.
        :rtype: None
        :raises AssertionError: The client leaks data, sends twice or mislabels a failure.
        """
        # 1. Simulate the peer and the signer without opening a host socket.
        client = self.api.Operator(self.homes["alice"])
        address = Mock()
        address.lstat.return_value.st_uid = os.getuid()
        for expected in ("C04", "C05", "C06", "C07", "C08", "C09"):
            peer = Mock()
            peer.makefile.return_value = io.BytesIO(
                b"0" * 64
                + b"\n"
                + (b'{"ok":false}\n' if expected == "C09" else b"secret")
            )
            if expected == "C04":
                peer.connect.side_effect = ConnectionRefusedError("secret")
            if expected == "C05":
                peer.makefile.return_value = io.BytesIO(b"secret\n")
            if expected == "C07":
                peer.sendall.side_effect = BrokenPipeError("secret")
            with self.subTest(expected=expected), patch.object(
                client.installation, "endpoint", return_value=address
            ), patch.object(self.api.socket, "socket") as factory, patch.object(
                self.api.SignedRequest, "sign", return_value=b"secret"
            ) as sign, patch.object(
                sys, "stderr", io.StringIO()
            ) as err, patch.object(
                sys, "stdout", io.StringIO()
            ) as out:
                factory.return_value.__enter__.return_value = peer
                if expected == "C06":
                    sign.side_effect = subprocess.CalledProcessError(1, "secret")
                # 2. Check the stage and count attempts, including a partial send.
                with self.assertRaises(SystemExit) as failure:
                    client.run(["check", "alice", "demo", "alice-one"])
                self.assertEqual(failure.exception.code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(expected, err.getvalue())
                self.assertNotIn("secret", err.getvalue())
                self.assertEqual(
                    peer.sendall.call_count, int(expected in ("C07", "C08", "C09"))
                )

    def test_listener_stages(self):
        """Keep the provider exit and signature failure local to the host.

        :returns: None.
        :rtype: None
        :raises AssertionError: The listener reveals an internal detail or loses the stage.
        """
        # 1. Send a forged proof, then invoke providers with reserved and unrelated exits.
        request = ["check", "alice", "demo", "alice-one"]
        for code, status in (("L06", None), ("P83", 83), ("P_EXIT", 7)):
            with self.subTest(code=code), patch.object(
                sys, "stderr", io.StringIO()
            ) as err:
                if status is not None:
                    body = b"import sys; print('secret'); sys.exit(%d)" % status
                    self.write(self.folder / "demo.py", body)
                    self.policy["providers"]["demo"]["sha256"] = hashlib.sha256(
                        body
                    ).hexdigest()
                    self.publish()
                response, _ = self.exchange(
                    request, "bob" if status is None else "alice"
                )
                # 2. Compare the wire response with the original one-field denial.
                self.assertEqual(response, {"ok": False})
                self.operator.diagnostics.join()
                self.assertIn(code, err.getvalue())
                self.assertNotIn("secret", err.getvalue())
                self.assertNotIn("alice", err.getvalue())

    def test_stalled_listener_diagnostic(self):
        """Return a generic denial while the host diagnostic writer waits.

        :returns: None.
        :rtype: None
        :raises AssertionError: A blocked diagnostic holds the request handler.
        """
        entered = threading.Event()
        release = threading.Event()
        timed_out = threading.Event()

        def stall(stage):
            """Hold the diagnostic writer until the handler returns.

            :param str stage: The listener's fixed failure code.
            :returns: None.
            :rtype: None
            """
            # 1. Signal entry before waiting for the test to release the writer.
            entered.set()
            if not release.wait(5):
                timed_out.set()

        # 1. Send one invalid proof to an in-memory listener.
        with patch.object(self.operator, "_report", side_effect=stall) as report:
            try:
                response, _ = self.exchange(
                    ["check", "alice", "demo", "alice-one"], "bob"
                )
                self.assertEqual(response, {"ok": False})
                self.assertTrue(entered.wait(2))
                self.assertFalse(timed_out.is_set())
            finally:
                release.set()
                self.operator.diagnostics.join()
            report.assert_called_once_with("L06")

    def test_detached_diagnostic(self):
        """Keep the detached provider failure private and clear it on recovery.

        :returns: None.
        :rtype: None
        :raises AssertionError: The supervisor loses the code or discloses it to the client.
        """
        # 1. Use a pinned test provider that emits private text and exits with code 83.
        body = PROVIDER.replace(
            b"sys.exit('PRIVATE ERROR')",
            b"print('private', file=sys.stderr)\n        sys.exit(83)",
        )
        self.write(self.folder / "demo.py", body)
        self.policy["providers"]["demo"]["sha256"] = hashlib.sha256(body).hexdigest()
        self.publish()
        name = "alice-fail"
        self.call("alice", "submit", name)
        self.wait("alice", name, "reconcile")
        diagnostic = self.folder / "demo.alice-fail.diagnostic"
        self.assertEqual(diagnostic.read_text(), "P83")
        self.assertEqual(diagnostic.stat().st_mode & 0o777, 0o600)
        claim = self.folder / "demo.alice-fail.claim"
        original = claim.read_bytes()
        self.assertNotIn("P83", json.dumps(self.call("alice", "status", name)))
        # 2. Start another listener object and recover the same claim successfully.
        self.operator = self.api.Operator(self.homes["host"])
        self.call("alice", "recover", name)
        self.wait("alice", name, "finished")
        self.assertFalse(diagnostic.exists())
        self.assertEqual(claim.read_bytes(), original)

    def test_expired_supervisor_diagnostic(self):
        """Record an expired supervisor deadline without invoking the provider.

        :returns: None.
        :rtype: None
        :raises AssertionError: A detached expired job executes or loses its timeout code.
        """
        # 1. Submit with the fixture clock two minutes behind the supervisor clock.
        self.operator.jobs.clock = lambda: time.time() - 121
        self.call("alice", "submit", "alice-expired")
        self.wait("alice", "alice-expired", "reconcile")
        # 2. Check the private record and the absence of a provider execution receipt.
        path = self.folder / "demo.alice-expired.diagnostic"
        self.assertEqual(path.read_text(), "P_TIMEOUT")
        self.assertFalse((self.folder / "alice-expired.runs").exists())

    def test_client_output_and_interrupts(self):
        """Report a lost reply or a closed output pipe after one signed request.

        :returns: None.
        :rtype: None
        :raises AssertionError: The client retries, discloses data or loses the failure stage.
        """
        # 1. Simulate a signed request, a reply interruption and a buffered output failure.
        client = self.api.Operator(self.homes["alice"])
        address = Mock()
        address.lstat.return_value.st_uid = os.getuid()
        for stage, code in (("C07", 130), ("C08", 130), ("C10", 130), ("C11", 1)):
            peer = Mock()
            stream = peer.makefile.return_value
            reply = b'{"ok":true,"data":"private"}\n'
            if stage == "C10":
                reply = b'{"ok":true,"data":{},"files":[]}\n'
            stream.readline.side_effect = [
                b"0" * 64 + b"\n",
                KeyboardInterrupt() if stage == "C08" else reply,
            ]
            if stage == "C07":
                peer.sendall.side_effect = KeyboardInterrupt()
            read_fd, write_fd = os.pipe()
            os.close(read_fd)
            with self.subTest(stage=stage), os.fdopen(
                write_fd, "w"
            ) as output, patch.object(sys, "stdout", output), patch.object(
                sys, "stderr", io.StringIO()
            ) as err, patch.object(
                client.installation, "endpoint", return_value=address
            ), patch.object(
                self.api.socket, "socket"
            ) as factory, patch.object(
                self.api.SignedRequest, "sign", return_value=b"signed"
            ), patch.object(
                client.artifacts, "receive", side_effect=KeyboardInterrupt
            ):
                factory.return_value.__enter__.return_value = peer
                # 2. Check the exit, local stage and single transmission before closing stdout.
                try:
                    with self.assertRaises(SystemExit) as failure:
                        client.run(["check", "alice", "demo", "alice-one"])
                    self.assertEqual(failure.exception.code, code)
                    self.assertIn(stage, err.getvalue())
                    self.assertNotIn("private", err.getvalue())
                    peer.sendall.assert_called_once()
                    output.flush()
                finally:
                    with open(os.devnull, "w") as sink:
                        os.dup2(sink.fileno(), output.fileno())
        # 3. Interrupt the foreground listener and verify conventional silent shutdown.
        with patch.object(client, "serve", side_effect=KeyboardInterrupt), patch.object(
            sys, "stderr", io.StringIO()
        ) as err, self.assertRaises(SystemExit) as stopped:
            client.run(["start"])
        self.assertEqual(stopped.exception.code, 130)
        self.assertEqual(err.getvalue(), "")

    def test_operator_profile(self):
        """Route the operator profile through Compose and reject retired commands.

        :returns: None.
        :rtype: None
        :raises AssertionError: A shell starts a stale task or changes arguments or status.
        """
        # 1. Record unrelated task arguments and simulate a Docker failure in each shell.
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
            home = self.homes["alice"]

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

    def test_installed_dispatch(self):
        """Check both installed shells from an unrelated, conflicting checkout.

        :returns: None.
        :rtype: None
        :raises AssertionError: A shell runs a local task or accepts the invalid operation.
        """
        # 1. Plant a local Makefile and verify that neither shell loads it.
        (self.cwd / "Makefile").write_text("$(shell touch intercepted)\n")
        # 2. Pass a literal Make expression as a client field to the installed interpreter.
        for shell in self.distribution.shells:
            with self.subTest(shell=shell):
                process = self.command(
                    "alice",
                    "check",
                    "alice",
                    "demo",
                    "$(shell touch intercepted)",
                    shell=shell,
                )
                out, err = process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0)
                self.assertEqual(out, "")
                self.assertIn("FAILURE", err)
                self.assertIn("C01", err)
                self.assertNotIn("Makefile", err)
                self.assertNotIn("make:", err)
                self.assertFalse((self.cwd / "intercepted").exists())

    def test_interrupted_and_expired(self):
        """A crash before acknowledgement retains a single nonrenewable claim.

        :returns: None.
        :rtype: None
        :raises AssertionError: A failed start loses the claim or permits late recovery.
        """
        # 1. Raise an error before the supervisor starts and inspect the surviving claim.
        with patch.object(self.api.Job, "start_supervisor", side_effect=OSError):
            self.call("alice", "submit", "alice-interrupted", False)
        self.call("alice", "submit", "alice-interrupted", False)
        self.wait("alice", "alice-interrupted", "reconcile")
        claim = self.folder / "demo.alice-interrupted.claim"
        record = json.loads(claim.read_text())
        # 2. Set the saved deadline in the past and check the recovery denial.
        record["deadline"] = 1
        claim.write_text(json.dumps(record))
        self.call("alice", "recover", "alice-interrupted", False)

    def test_host_environment(self):
        """Reject provider grants that replace host paths or forward AWS credentials.

        :returns: None.
        :rtype: None
        :raises AssertionError: An unsafe grant succeeds or the corrected grant fails.
        """
        # 1. Request status with a provider policy that forwards each prohibited variable.
        for name in ("HOME", "PATH", "AWS_PROFILE"):
            with self.subTest(name=name):
                self.operator.environment = {name: "untrusted"}
                self.policy["providers"]["demo"]["environment"] = [name]
                self.publish()
                self.call("alice", "status", "alice-one", False)
        # 2. Remove the environment grants and repeat the request on the same listener.
        self.policy["providers"]["demo"]["environment"] = []
        self.publish()
        self.call("alice", "status", "alice-one")

    def test_independent_registries(self):
        """Read the same active job lock from listeners created before and after submission.

        :returns: None.
        :rtype: None
        :raises AssertionError: Another registry loses the active state or permits a duplicate.
        :raises OSError: The fixture cannot retain the simulated supervisor lock.
        """
        # 1. Duplicate the inherited descriptor to keep the lock as a real supervisor would.
        api = self.api
        request = api.SignedRequest(["submit", "alice", "demo", "alice-pending"])
        provider = api.Provider(
            self.operator.installation, request, self.policy["providers"]["demo"], {}
        )
        job = api.Job(self.operator.jobs, request, provider)
        plan = provider.invoke("authorize-submit", 2, None)
        with job.lock_path.open("a") as worker:
            api.fcntl.flock(worker, api.fcntl.LOCK_EX | api.fcntl.LOCK_NB)
            job.reserve(plan)
            # 2. Read the active phase and reject duplicate submission in another listener.
            self.operator = api.Operator(self.homes["host"])
            pending = self.call("alice", "status", "alice-pending")
            self.assertEqual(pending["execution"], "active")
            self.call("alice", "submit", "alice-pending", False)
        self.assertEqual(
            self.call("alice", "status", "alice-pending")["execution"], "reconcile"
        )

    def test_claim_publication_is_atomic(self):
        """Fault claim publication before linkage, then verify exclusivity and intact data.

        :returns: None.
        :rtype: None
        :raises AssertionError: A failed write leaks a claim or a second writer replaces one.
        :raises OSError: The fixture cannot read the claim.
        """
        # 1. Inject a failed publication and check that only the completed record can appear.
        api = self.api
        claim = self.folder / "demo.job.claim"
        with patch.object(api.os, "link", side_effect=OSError("no publication")):
            with self.assertRaises(OSError):
                api.Job._write_record(claim, '{"run":"first"}', exclusive=True)
        self.assertFalse(claim.exists())
        # 2. Publish a complete claim and check that a second claim cannot replace it.
        api.Job._write_record(claim, '{"run":"first"}', exclusive=True)
        with self.assertRaises(FileExistsError):
            api.Job._write_record(claim, '{"run":"other"}', exclusive=True)
        self.assertEqual(json.loads(claim.read_text()), {"run": "first"})

    def test_wire_size_and_request_deadline(self):
        """Check multibyte response sizing and a total deadline across request reads.

        :returns: None.
        :rtype: None
        :raises AssertionError: The protocol escapes Unicode, omits the newline from its byte
            count or reads beyond the original deadline.
        """
        # 1. Encode valid multibyte text and reject a packet exceeding the bound by one byte.
        api = self.api
        data = {"data": "é" * 10000}
        packet = api.Response.encode(data)
        self.assertLess(len(packet), api.LIMIT)
        self.assertEqual(json.loads(packet), data)
        self.assertIn("é".encode(), packet)
        overhead = len(api.Response.encode({"data": ""}))
        at_limit = "a" * (api.LIMIT - overhead)
        self.assertEqual(len(api.Response.encode({"data": at_limit})), api.LIMIT)
        with self.assertRaises(ValueError):
            api.Response.encode({"data": at_limit + "a"})
        # 2. Return one byte before the deadline, then advance the clock past it.
        reader = Mock()
        reader.read1.side_effect = [b"[", b"]\n"]
        connection = Mock()
        with patch.object(
            api.time, "monotonic", side_effect=[0, 1, api.REQUEST_TIMEOUT + 1]
        ):
            with self.assertRaises(TimeoutError):
                api.Operator._read_request(reader, connection)
        reader.read1.assert_called_once()

    def test_provider_bounds_output_and_terminates_descendants(self):
        """Stop a verbose provider and a timed-out provider with a child in its group.

        :returns: None.
        :rtype: None
        :raises AssertionError: The output limit stalls or an expired provider leaves a child.
        :raises OSError: The test cannot write the provider or open the child's lock.
        """
        # 1. Prepare a verbose provider whose output exceeds the bound before it would exit.
        api = self.api
        request = api.SignedRequest(["check", "alice", "demo", "alice-one"])
        path = self.folder / "demo.py"
        code = (
            b"import os, time\n"
            + f"os.write(1, b'x' * {api.LIMIT // 2 + 1})\n".encode()
            + b"time.sleep(30)\n"
        )
        self.write(path, code)
        provider = api.Provider(
            self.operator.installation,
            request,
            {"sha256": hashlib.sha256(code).hexdigest()},
            {},
        )
        with self.assertRaisesRegex(ValueError, "Oversized provider response"):
            provider.invoke("check", 3, None)
        # 2. Hold a second lock in the descendant until the provider's group gets a signal.
        code = b"""import subprocess, sys, time
child = '''
import fcntl, time
from pathlib import Path
with open("child.lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path("child.started").touch()
    time.sleep(30)
'''
subprocess.Popen([sys.executable, "-c", child])
time.sleep(30)
"""
        self.write(path, code)
        provider = api.Provider(
            self.operator.installation,
            request,
            {"sha256": hashlib.sha256(code).hexdigest()},
            {},
        )
        with self.assertRaises(subprocess.TimeoutExpired):
            provider.invoke("check", 1, None)
        # 3. Check that the child acquired the lock and released it after the deadline.
        self.assertTrue((self.folder / "child.started").is_file())
        with (self.folder / "child.lock").open("a") as lock:
            for _ in range(20):
                try:
                    api.fcntl.flock(lock, api.fcntl.LOCK_EX | api.fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.05)
            else:
                self.fail("The descendant retained its lock after the deadline")

    def test_protected_results(self):
        """Transfer an authorized file and reject truncation and traversal.

        :returns: None.
        :rtype: None
        :raises AssertionError: File contents change or unsafe transfers succeed.
        """
        # 1. Write a fixture artifact in the claimed run's directory and compute its digest.
        run = "run"
        folder = self.folder / "demo" / "runs" / run
        folder.mkdir(parents=True)
        data = b"review evidence"
        (folder / "health.html").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        job = Mock(key=("demo", "alice-one"), record={"run": run})
        # 2. Read the transmitted manifest and compare the received file with the fixture bytes.
        wire = io.BytesIO()
        self.operator.artifacts.send(wire, job, {"artifacts": {"health.html": digest}})
        wire.seek(0)
        manifest = json.loads(wire.readline())["files"]
        output = self.operator.artifacts.receive(wire, manifest)
        self.assertEqual((Path(output) / "health.html").read_bytes(), data)
        # 3. Check rejection of truncated bytes, a digest mismatch and a parent-directory path.
        for bad in (b"short", b"x" * len(data)):
            with self.assertRaises(ValueError):
                self.operator.artifacts.receive(io.BytesIO(bad), manifest)
        with self.assertRaises(PermissionError):
            self.operator.artifacts.send(
                wire, job, {"artifacts": {"../secret": digest}}
            )
        # 4. Reject a changed file before sending a manifest, even through a valid home alias.
        alias = self.folder.parent / "host-alias"
        alias.symlink_to(self.folder.parent, target_is_directory=True)
        sender = self.api.Artifacts(alias / self.folder.name)
        sender.send(io.BytesIO(), job, {"artifacts": {"health.html": digest}})
        (folder / "health.html").write_bytes(b"unapproved")
        untouched = io.BytesIO()
        with self.assertRaises(PermissionError):
            sender.send(untouched, job, {"artifacts": {"health.html": digest}})
        self.assertEqual(untouched.getvalue(), b"")
