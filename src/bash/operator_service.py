"""Local, signed requests to installed application providers."""

import base64
import fcntl
import hashlib
import json
import os
import queue
import re
import secrets
import selectors
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from ptcolors.ptcolors import PTColors

# Protocol v1 signs compact JSON and caps the response header at 64 KiB.
NAMESPACE = "eci.dcpu.operator.v1"
VERBS = ("check", "submit", "status", "result", "recover")
LIMIT = 65536
CHUNK = 1024 * 1024
AUTH_TIMEOUT = 600
REQUEST_TIMEOUT = 10
REQUEST_LIMIT = 4096
# Hold at most one pending diagnostic per available handler slot.
HANDLER_LIMIT = 16


class Response:
    """Encode replies within the client's line-length limit."""

    @staticmethod
    def encode(value):
        """Return a UTF-8 JSON line that fits the protocol limit.

        :param dict value: The protocol response with authorization and result fields.
        :returns: The complete UTF-8 response line, including its final newline.
        :rtype: bytes
        :raises ValueError: The encoded response exceeds the protocol limit.
        :raises TypeError: A response field cannot be encoded as JSON.
        """
        # 1. Encode Unicode directly and count the complete packet in bytes.
        packet = (
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            + b"\n"
        )
        if len(packet) > LIMIT:
            raise ValueError("Oversized response")
        return packet


class Installation:
    """Resolve the host or client's private files independently of the caller's cwd."""

    def __init__(self, home):
        """Bind the account's home path without touching its files.

        :param pathlib.Path home: The home directory of the local account.
        :returns: None.
        :rtype: None
        """
        # 1. Derive the operator directory from the account's home path.
        self.home = home
        self.root = home / ".eci-operator"

    @staticmethod
    def endpoint(uid):
        """Return the socket path for a numeric UID or reject an unsafe owner.

        The service creates the directory when the requested UID matches the
        process UID. It checks existing directories without changing their modes.

        :param int uid: The numeric user ID of the service owner.
        :returns: The socket path inside the owner's verified directory.
        :rtype: pathlib.Path
        :raises PermissionError: The directory has an unsafe owner, mode or file type.
        :raises OSError: The directory cannot be created or inspected.
        """
        # 1. Build the socket directory path from the requested UID.
        folder = Path("/tmp") / ("eci-dcpu-" + str(uid))
        # 2. Create the directory only if the requested UID matches the process UID.
        if uid == os.getuid():
            try:
                # 2.1 Create the directory with mode 0700, then set mode 0711 for traversal.
                folder.mkdir(mode=0o700)
                folder.chmod(0o711)
            except FileExistsError:
                # 2.2 Check the existing directory below without changing its permissions.
                pass
        # 3. Reject links, non-directories, owner mismatches and group or other write access.
        if (
            folder.is_symlink()
            or not folder.is_dir()
            or folder.stat().st_uid != uid
            or folder.stat().st_mode & 0o022
        ):
            raise PermissionError("Unexpected service owner")
        return folder / "service.sock"

    @staticmethod
    def private(path):
        """Return the path or raise PermissionError for shared or foreign files.

        :param pathlib.Path path: The existing file or directory to inspect without following a
            final link.
        :returns: The original path after the ownership and mode checks.
        :rtype: pathlib.Path
        :raises PermissionError: The entry is shared, foreign, linked or of an unsupported
            type.
        :raises OSError: The entry cannot be inspected.
        """
        # 1. Read the entry with lstat and check its owner, mode and file type.
        info = path.lstat()
        if (
            path.is_symlink()
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or not (path.is_file() or path.is_dir())
        ):
            raise PermissionError("Unsafe operator path")
        return path


class SignedRequest:
    """Bind an operator and a single challenge to all four request fields."""

    def __init__(self, request):
        """Reject unsafe identifiers before constructing paths or signing bytes.

        :param list[str] request: The operation, identity, application and job name, in wire
            order.
        :returns: None.
        :rtype: None
        :raises ValueError: The field count, verb or identifier syntax violates the protocol.
        """
        # 1. Check the four fields, the allowed verbs and each identifier's syntax.
        if (
            not isinstance(request, list)
            or len(request) != 4
            or request[0] not in VERBS
            or not all(
                isinstance(item, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", item)
                for item in request
            )
        ):
            raise ValueError("Invalid operation or identifier")

        self.fields = request
        self.verb, self.actor, self.app, self.name = request

    def _payload(self, nonce):
        """Return the exact bytes covered by a challenge and all four request fields.

        :param str nonce: The fresh challenge from the listener for this connection.
        :returns: The compact UTF-8 JSON containing the challenge and all four fields.
        :rtype: bytes
        """
        # 1. Encode the challenge and ordered fields as compact UTF-8 JSON.
        return json.dumps([nonce, self.fields], separators=(",", ":")).encode()

    def sign(self, home, nonce):
        """Return the signed request line or propagate a failed SSH signing attempt.

        :param pathlib.Path home: The home directory of the local account.
        :param str nonce: The fresh challenge from the listener for this connection.
        :returns: A newline-terminated JSON message with the request and its Base64 signature.
        :rtype: bytes
        :raises subprocess.SubprocessError: OpenSSH fails to sign or exceeds its time limit.
        :raises OSError: The signing executable cannot start.
        """
        # 1. Call ssh-keygen with the actor's key and the protocol namespace.
        signature = subprocess.check_output(
            [
                "/usr/bin/ssh-keygen",
                "-Y",
                "sign",
                "-f",
                str(home / ".ssh" / ("eci-" + self.actor)),
                "-n",
                NAMESPACE,
            ],
            input=self._payload(nonce),
            timeout=9,
            stderr=subprocess.DEVNULL,
        )
        # 2. Base64-encode the signature and append it to the request in one JSON line.
        message = [self.fields, base64.b64encode(signature).decode()]
        return json.dumps(message).encode() + b"\n"

    def authenticate(self, installation, nonce, signature, now):
        """Return the current provider grant or reject an expired or invalid proof.

        Read the policy on each request and remove the temporary signer and proof
        files after verification.

        :param Installation installation: The installation that checks the host account's
            private files.
        :param str nonce: The fresh challenge from the listener for this connection.
        :param str signature: The Base64 encoding of the detached SSH signature.
        :param float now: The current time in Unix seconds for the expiry check.
        :returns: The provider settings from the policy for this application.
        :rtype: dict
        :raises KeyError: The policy lacks the identity, application or a required field.
        :raises PermissionError: The policy file is unsafe or the grant has expired or
            excludes the verb.
        :raises ValueError: The policy, public key or signature encoding is malformed.
        :raises subprocess.SubprocessError: OpenSSH rejects the proof or times out.
        :raises OSError: The host cannot read the policy or create temporary verification
            files.
        """
        # 1. Read the policy and check the actor's expiry and application grant.
        root = installation.root
        verb, actor, app, _ = self.fields
        policy = json.loads(installation.private(root / "policy.json").read_text())
        grant = policy["operators"][actor]
        if now >= grant["expires"] or verb not in grant["apps"][app]:
            raise PermissionError("Denied")
        # 2. Write the actor's Ed25519 key and decode the signature into temporary files.
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            signer = Path(tmp) / "signer"
            key = grant["key"]
            if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", key):
                raise ValueError("Invalid public key")
            signer.write_text(actor + " " + key + "\n")
            proof = Path(tmp) / "proof"
            proof.write_bytes(base64.b64decode(signature, validate=True))
            # 3. Verify the signed challenge and request with the temporary signer file.
            subprocess.run(
                [
                    "/usr/bin/ssh-keygen",
                    "-Y",
                    "verify",
                    "-f",
                    str(signer),
                    "-I",
                    actor,
                    "-n",
                    NAMESPACE,
                    "-s",
                    str(proof),
                ],
                input=self._payload(nonce),
                check=True,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={},
            )
        return policy["providers"][app]


class Provider:
    """Run one verified copy of the application, even if its file changes later."""

    def __init__(self, installation, request, provider, environment):
        """Pin the approved provider bytes and filter the host environment or deny access.

        :param Installation installation: The installation that checks the host account's
            private files.
        :param SignedRequest request: The validated operator request for this application and
            job.
        :param dict provider: The provider format, approved SHA-256 and optional environment
            allowlist.
        :param collections.abc.Mapping environment: The host variables available for explicit
            forwarding.
        :returns: None.
        :rtype: None
        :raises PermissionError: The file, digest or requested environment violates policy.
        :raises OSError: The host cannot read the provider file.
        :raises KeyError: The provider has no approved digest.
        """
        # 1. Read the configured script or zipapp and compare its SHA-256 with the policy.
        self.root = installation.root
        self.request = request
        self.grant = provider
        app = request.app
        suffix = ".pyz" if provider.get("format") == "zipapp" else ".py"
        self.code = installation.private(self.root / (app + suffix)).read_bytes()
        if hashlib.sha256(self.code).hexdigest() != provider["sha256"]:
            raise PermissionError("Unrecognized provider")
        # 2. Set HOME and PATH, then filter the names in the provider's allowlist.
        self.env = {"HOME": str(installation.home), "PATH": "/usr/bin:/bin"}
        for name in provider.get("environment", []):
            if name in environment and re.fullmatch("[A-Z][A-Z0-9_]*", name):
                if name in ("HOME", "PATH") or name.startswith(
                    ("AWS_", "DYLD_", "LD_", "PYTHON", "DOCKER_")
                ):
                    raise PermissionError("Unsafe environment")
                self.env[name] = environment[name]

    def invoke(self, verb, timeout, record, worker=None):
        """Return bounded JSON for a claim. Propagate process failures and timeouts in seconds.

        Run the verified copy in an isolated interpreter. The caller retains
        ownership of the optional lock file.

        :param str verb: The provider operation or authorization probe.
        :param int or float timeout: The maximum subprocess runtime in seconds.
        :param dict or None record: The existing job claim, or None before reservation.
        :param typing.TextIO or None worker: The open lock file object, or None for queries and
            authorization probes.
        :returns: The decoded JSON value from the provider's standard output.
        :rtype: object
        :raises ValueError: The response exceeds the size limit or contains invalid JSON.
        :raises subprocess.SubprocessError: The provider exits unsuccessfully or times out.
        :raises OSError: The host cannot stage or start the provider.
        """
        # 1. Set one monotonic deadline, then stage the verified provider bytes.
        deadline = time.monotonic() + timeout
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            program = Path(directory) / "provider"
            program.write_bytes(self.code)
            command = [
                sys.executable,
                "-I",
                str(program),
                verb,
                self.request.actor,
                self.request.name,
                json.dumps(record, separators=(",", ":")),
            ]
            # 2. Deny an expired launch and start Python in its own session.
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(command, timeout)
            with subprocess.Popen(
                command,
                cwd=self.root,
                env=self.env,
                stdin=subprocess.DEVNULL,
                pass_fds=(worker.fileno(),) if worker else (),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as process:
                return self._read_response(process, deadline, timeout)

    @staticmethod
    def failure_code(error):
        """Select a local dispatch code without copying provider output.

        :param Exception error: The exception from a job dispatch.
        :returns: A reserved provider code or the general dispatch code.
        :rtype: str
        """
        # 1. Map only the reserved exit range and the subprocess deadline.
        if isinstance(error, subprocess.TimeoutExpired):
            return "P_TIMEOUT"
        if isinstance(error, subprocess.CalledProcessError):
            return f"P{error.returncode}" if 80 <= error.returncode <= 89 else "P_EXIT"
        return "L09"

    @staticmethod
    def _read_response(process, deadline, timeout):
        """Read bounded stdout and stop the entire provider group on failure.

        :param subprocess.Popen process: The running provider and its dedicated process group.
        :param float deadline: The monotonic deadline for reading and exit, in seconds.
        :param int or float timeout: The original time budget in seconds, for timeout errors.
        :returns: The decoded JSON response from the provider.
        :rtype: object
        :raises ValueError: The output exceeds the byte limit or contains invalid JSON.
        :raises subprocess.SubprocessError: The provider fails or exceeds the deadline.
        :raises OSError: The output pipe or process group operation fails.
        """
        # 1. Prepare the bounded output buffer and obtain the standard-output pipe.
        output = bytearray()
        response_limit = LIMIT // 2
        pipe = process.stdout
        assert pipe is not None

        try:
            # 2. Wait for readable output and buffer at most one byte beyond the limit.
            with selectors.DefaultSelector() as selector:
                selector.register(pipe, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(process.args, timeout)
                    block = os.read(pipe.fileno(), response_limit - len(output) + 1)
                    if not block:
                        break
                    output.extend(block)
                    if len(output) > response_limit:
                        raise ValueError("Oversized provider response")
            # 3. Reap the process within the same deadline.
            status = process.wait(timeout=max(0, deadline - time.monotonic()))
        except (ValueError, OSError, subprocess.TimeoutExpired):
            # 3.1 Send SIGKILL to the group, including descendants that inherited the pipe.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        # 4. Decode the complete reply only after a successful exit.
        if status:
            raise subprocess.CalledProcessError(status, process.args)
        return json.loads(output)


class JobRegistry:
    """Acquire and hand off durable job locks."""

    def __init__(self, installation, clock):
        """Store the installation and clock shared by this account's jobs.

        :param Installation installation: The installation that checks the host account's
            private files.
        :param collections.abc.Callable[[], float] clock: The clock returning seconds since
            the Unix epoch.
        :returns: None.
        :rtype: None
        """
        # 1. Store the filesystem boundary and the clock used to reserve jobs.
        self.installation = installation
        self.clock = clock

    def start(self, job, plan):
        """Reserve a job under its exclusive lock and hand it to a detached supervisor.

        :param Job job: The job that owns the lock, claim and state paths.
        :param dict plan: The provider authorization with minutes and the plan digest.
        :returns: The local acceptance receipt after the supervisor starts.
        :rtype: dict
        :raises PermissionError: A worker owns the lock or recovery is invalid.
        :raises OSError: The lock, durable reservation or process start fails.
        """
        # 1. Hold the exclusive lock through reservation and supervisor startup.
        with job.lock_path.open("a") as worker:
            try:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PermissionError("Active") from exc
            job.reserve(plan)
            job.start_supervisor(worker)
        return {"state": "accepted"}


class Job:
    """Manage one durable application/job claim across submissions and recovery."""

    def __init__(self, registry, request, provider):
        """Load the existing private claim, if any, for this verified provider.

        :param JobRegistry registry: The listener registry that tracks active workers.
        :param SignedRequest request: The validated operator request for this application and
            job.
        :param Provider provider: The verified application runner for this request.
        :returns: None.
        :rtype: None
        :raises OSError: The existing claim is inaccessible or unsafe.
        :raises ValueError: The existing claim contains invalid JSON.
        """
        # 1. Use the application and job names to locate the claim and state files.
        self.registry = registry
        self.provider = provider
        self.verb = request.verb
        self.key = request.app, request.name
        storage = registry.installation
        self.claim = storage.root / (".".join(self.key) + ".claim")
        self.state = self.claim.with_suffix(".state")
        self.diagnostic = self.claim.with_suffix(".diagnostic")
        self.lock_path = self.claim.with_suffix(".lock")
        self.record = None
        if self.claim.exists():
            self.record = json.loads(storage.private(self.claim).read_text())

    def reserve(self, plan):
        """Persist a new claim or reject recovery of a changed, expired or finished run.

        Call while holding the job lock. A submission creates and flushes a UUID and
        deadline. Recovery retains both. Mark the job for reconciliation before
        starting the worker.

        :param dict plan: The approved duration in minutes and SHA-256 plan digest.
        :returns: None.
        :rtype: None
        :raises FileExistsError: Another submission already owns this job.
        :raises PermissionError: Recovery lacks a matching, unfinished and unexpired claim.
        :raises OSError: The host cannot persist the claim or state.
        """
        # 1. Convert the approved minutes to seconds and assign the new UUID and deadline.
        if self.verb == "submit":
            self.record = {
                "plan": plan,
                "run": str(uuid.uuid4()),
                "deadline": self.registry.clock() + plan["minutes"] * 60,
            }
            # 1.1 Flush a private file, then publish it without replacing a prior claim.
            self._write_record(self.claim, json.dumps(self.record), exclusive=True)
        elif (
            not self.record
            or self.record["plan"] != plan
            or self.record["deadline"] <= self.registry.clock()
        ):
            raise PermissionError("Invalid recovery")
        # 2. Reject a finished job and mark any other reservation for reconciliation.
        if self.state.exists() and self.state.read_text() == "finished":
            raise PermissionError("Completed")
        # 3. Remove the previous attempt's code while holding the worker lock.
        self.diagnostic.unlink(missing_ok=True)
        self._write_record(self.state, "reconcile")

    @staticmethod
    def _write_record(path, value, *, exclusive=False):
        """Synchronize a private record and publish it under its final name.

        :param pathlib.Path path: The destination in the private operator directory.
        :param str value: The complete text to store.
        :param bool exclusive: Publish the record only when the destination is absent.
        :returns: None.
        :rtype: None
        :raises OSError: Staging, publication or synchronization fails.
        """
        # 1. Flush the complete record in the destination directory.
        with tempfile.TemporaryDirectory(dir=path.parent) as staging:
            candidate = Path(staging) / "record"
            with candidate.open("x") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())
            # 2. Link an exclusive claim or replace a mutable state record.
            if exclusive:
                os.link(candidate, path)
            else:
                candidate.replace(path)
        # 3. Flush the directory entry before returning to the caller.
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def start_supervisor(self, worker):
        """Start a detached supervisor with the approved grant and an inherited lock.

        :param typing.TextIO worker: The open file object holding the exclusive job lock.
        :returns: None after transferring the lock to the supervisor.
        :rtype: None
        :raises OSError: The host cannot stage the arguments or start the supervisor.
        """
        # 1. Stage the validated arguments in a private, already open descriptor.
        with tempfile.TemporaryFile(dir=self.claim.parent) as arguments:
            arguments.write(
                json.dumps([self.provider.request.fields, self.provider.grant]).encode()
            )
            arguments.seek(0)
            # 2. Start the supervisor in another session and pass it the locked descriptor.
            process = subprocess.Popen(
                [sys.executable, "-I", __file__, "--supervise", str(worker.fileno())],
                env=self.provider.env,
                stdin=arguments,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(worker.fileno(),),
                start_new_session=True,
            )
        # 3. Reap the process while the listener lives. The supervisor owns the job itself.
        try:
            threading.Thread(target=process.wait, daemon=True).start()
        except RuntimeError:
            # 3.1 Keep the accepted job running if the listener cannot start a reaper thread.
            pass

    @classmethod
    def supervise(cls, descriptor, arguments):
        """Reload the approved provider and supervise its process independently.

        Record a failed attempt's stage beside the private claim before releasing
        the lock. Keep the reconciliation marker if the host cannot save the code.

        :param int descriptor: The inherited numeric file descriptor for the locked job.
        :param typing.BinaryIO arguments: The open private file object with the signed request
            fields and approved provider grant.
        :returns: None after the provider exits or the claim requires reconciliation.
        :rtype: None
        """
        # 1. Recover the original grant and verify that the descriptor belongs to its job.
        try:
            with os.fdopen(descriptor, "a") as worker:
                fields, grant = json.load(arguments)
                request = SignedRequest(fields)
                installation = Installation(Path.home())
                provider = Provider(installation, request, grant, os.environ)
                job = cls(JobRegistry(installation, time.time), request, provider)
                if not os.path.samestat(os.fstat(descriptor), job.lock_path.stat()):
                    raise PermissionError("Invalid worker lock")
                # 2. Run only while the saved claim gives the provider time to execute.
                remaining = job.record["deadline"] - time.time()
                if remaining <= 0:
                    job._write_record(job.diagnostic, "P_TIMEOUT")
                    return
                try:
                    provider.invoke(job.verb, remaining, job.record, worker)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    # 2.1 Persist only the code while this supervisor still owns the lock.
                    job._write_record(job.diagnostic, Provider.failure_code(error))
                    return
                job._write_record(job.state, "finished")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            # 3. Leave the reconciliation marker if validation, execution or publication fails.
            return

    def _phase(self):
        """Report whether any listener's supervisor still owns the job lock.

        :returns: The active phase, saved checkpoint or reconciliation status.
        :rtype: str
        :raises OSError: The lock or checkpoint is inaccessible.
        """
        # 1. Check the durable lock before reading the saved phase.
        with self.lock_path.open("a") as candidate:
            try:
                fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "active"
            return self.state.read_text() if self.state.exists() else "reconcile"

    def dispatch(self):
        """Return a provider response or schedule one authorized worker. Reject malformed plans.

        Queries leave the claim unchanged. Submission and recovery require a separate
        authorization before the registry starts a worker.

        :returns: The provider response, the job status or the local acceptance receipt.
        :rtype: object
        :raises KeyError: The provider omitted a required plan field.
        :raises TypeError: The plan does not have the expected JSON types.
        :raises ValueError: The authorization or provider output is invalid.
        :raises OSError: The job cannot acquire a lock or reserve the requested work.
        :raises subprocess.SubprocessError: The provider fails or times out.
        """
        # 1. Send queries to the provider and add the local phase to a claimed job's status.
        if self.verb in ("status", "result", "check"):
            result = self.provider.invoke(self.verb, AUTH_TIMEOUT, self.record)
            if self.verb == "status" and self.record:
                return {"provider": result, "execution": self._phase()}
            return result
        # 2. Validate the provider's SHA-256 digest and integer duration in minutes.
        plan = self.provider.invoke("authorize-" + self.verb, AUTH_TIMEOUT, self.record)
        minutes = plan["minutes"]
        if (
            set(plan) != {"minutes", "digest"}
            or type(minutes) is not int
            or not 1 <= minutes <= 525600
            or not re.fullmatch("[0-9a-f]{64}", plan["digest"])
        ):
            raise ValueError("Invalid authorization")
        return self.registry.start(self, plan)


class Artifacts:
    """Exchange approved files between isolated host and client directories."""

    def __init__(self, root):
        """Use the account's private operator directory for all transfers.

        :param pathlib.Path root: The private operator directory for the local account.
        :returns: None.
        :rtype: None
        """
        # 1. Store the root path for incoming files and completed result directories.
        self.root = root

    def send(self, stream, job, result):
        """Verify private artifact snapshots before writing any response bytes.

        :param typing.BinaryIO stream: The caller's binary output stream for this connection.
        :param Job job: The claimed job that owns the run directory.
        :param dict result: The provider result mapping permitted artifact names to SHA-256
            digests.
        :returns: None.
        :rtype: None
        :raises PermissionError: An artifact path, file type, link count or digest is unsafe.
        :raises ValueError: The manifest exceeds the protocol limit.
        :raises OSError: An artifact or transport operation fails.
        """
        # 1. Resolve the verified account directory before checking the claimed run path.
        base = self.root.resolve(strict=True)
        root = base / job.key[0] / "runs" / job.record["run"]
        if root.resolve(strict=True) != root:
            raise PermissionError("Unsafe artifact root")
        # 2. Copy the approved file bytes into private snapshots before sending the manifest.
        with tempfile.TemporaryDirectory(dir=base) as directory:
            staging = Path(directory)
            manifest = {}
            for name, digest in result["artifacts"].items():
                if not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name
                ) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise PermissionError("Invalid artifact")
                size = self._snapshot(root / name, staging / name, digest)
                manifest[name] = [size, digest]
            # 3. Stream only the verified snapshots, in manifest order.
            stream.write(
                Response.encode({"ok": True, "data": result, "files": manifest})
            )
            for name in manifest:
                with (staging / name).open("rb") as source:
                    shutil.copyfileobj(source, stream, CHUNK)

    @staticmethod
    def _snapshot(path, target, expected):
        """Copy a regular unshared file and verify the copied bytes against the approved hash.

        :param pathlib.Path path: The artifact path in the claimed run directory.
        :param pathlib.Path target: The new snapshot path in the private staging directory.
        :param str expected: The approved lowercase SHA-256 digest.
        :returns: The size of the verified snapshot in bytes.
        :rtype: int
        :raises PermissionError: The file is linked, irregular, changed or has the wrong digest.
        :raises OSError: The source or snapshot cannot be opened, read or written.
        """
        # 1. Open without following a link or blocking on a substituted special file.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("Unsafe artifact")
            # 2. Copy and hash only the recorded byte count.
            remaining = info.st_size
            digest = hashlib.sha256()
            with target.open("xb") as snapshot:
                while remaining:
                    data = source.read(min(remaining, CHUNK))
                    if not data:
                        raise PermissionError("Incomplete artifact")
                    snapshot.write(data)
                    digest.update(data)
                    remaining -= len(data)
            # 3. Reject an extended or unapproved artifact before sending its snapshot.
            if source.read(1) or digest.hexdigest() != expected:
                raise PermissionError("Artifact changed")
        return info.st_size

    def receive(self, stream, manifest):
        """Verify every byte before exposing a fresh, private result directory.

        Stage all files privately. Publish the directory only after the entire
        transfer passes verification.

        :param typing.BinaryIO stream: The caller's binary input stream for this connection.
        :param dict manifest: The mapping from file names to byte counts and SHA-256 digests.
        :returns: The path to the newly published private result directory.
        :rtype: str
        :raises ValueError: A name, length or checksum is invalid, or the transfer ends early.
        :raises OSError: Reading the stream or writing the local results fails.
        """
        # 1. Stage each file and hash its bytes while counting down the declared size.
        with tempfile.TemporaryDirectory(dir=self.root) as staging:
            folder = Path(staging) / "results"
            folder.mkdir(mode=0o700)
            for name, (size, digest) in manifest.items():
                if (
                    not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name)
                    or type(size) is not int
                    or size < 0
                ):
                    raise ValueError("Invalid artifact")
                value = hashlib.sha256()
                with (folder / name).open("xb") as output:
                    while size:
                        data = stream.read(min(size, CHUNK))
                        if not data:
                            raise ValueError("Incomplete artifact")
                        output.write(data)
                        value.update(data)
                        size -= len(data)
                if value.hexdigest() != digest:
                    raise ValueError("Artifact mismatch")
            # 2. Rename the staging directory after the final checksum matches.
            target = self.root / ("results-" + secrets.token_hex(12))
            folder.rename(target)
            return str(target)


class Handler(socketserver.StreamRequestHandler):
    """Adapt the Unix socket streams to the operator protocol."""

    def handle(self):
        """Process one request. Let the server close a broken transport.

        :returns: None.
        :rtype: None
        :raises OSError: The connection fails while exchanging the challenge or response.
        """
        # 1. Pass both streams and the connected socket to the listener's operator.
        self.server.operator.handle(self.rfile, self.wfile, self.connection)


class Service(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Keep status available during independent long operations."""

    daemon_threads = True

    def __init__(self, address, operator):
        """Bind a Unix socket for this operator or propagate the bind error.

        :param pathlib.Path address: The listener socket path in the verified owner directory.
        :param Operator operator: The account service shared by this listener's request
            threads.
        :returns: None.
        :rtype: None
        :raises OSError: The socket cannot bind or start listening.
        """
        # 1. Create a bounded semaphore for this listener's connection threads.
        self.slots = threading.BoundedSemaphore(HANDLER_LIMIT)
        self.operator = operator
        super().__init__(str(address), Handler)

    def process_request(self, request, client_address):
        """Bound concurrent signers and release overload without allocating threads.

        Close the socket on overload. Otherwise let the worker release the reserved
        connection slot.

        :param socket.socket request: The connected Unix socket for this request.
        :param str or bytes client_address: The Unix peer address from the socket server.
        :returns: None.
        :rtype: None
        :raises RuntimeError: The server cannot start a worker thread.
        :raises OSError: The server cannot shut down a rejected socket.
        """
        # 1. Close the socket if the semaphore has no free slot.
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            # 2. Start the request thread and release the slot if startup fails.
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        """Release one connection slot even on a broken transport.

        Delegate the exchange and socket shutdown to the server. Release the reserved
        slot even when request handling fails.

        :param socket.socket request: The connected Unix socket for this request.
        :param str or bytes client_address: The Unix peer address from the socket server.
        :returns: None.
        :rtype: None
        """
        try:
            # 1. Run the parent handler and release the semaphore in the finally block.
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        """Discard transport failures without recording private request data.

        Suppress the default traceback to keep the caller's private data off the host
        terminal.

        :param socket.socket request: The connected Unix socket for this request.
        :param str or bytes client_address: The Unix peer address from the socket server.
        :returns: None.
        :rtype: None
        """
        # 1. Return without calling the server's default traceback handler.
        return None


class Operator:
    """Connect installed command dispatch to a single account and its job registry."""

    def __init__(self, home, clock=time.time, environment=None):
        """Bind the home path, seconds clock and optional host environment for this session.

        :param pathlib.Path home: The home directory of the local account.
        :param collections.abc.Callable clock: The clock returning Unix seconds. Defaults to
            the system clock.
        :param collections.abc.Mapping or None environment: The host variables to filter. None
            selects the process environment.
        :returns: None.
        :rtype: None
        """
        # 1. Create the account's storage, job registry and artifact handler.
        self.installation = Installation(home)
        self.root = self.installation.root
        self.environment = os.environ if environment is None else environment
        self.jobs = JobRegistry(self.installation, clock)
        self.artifacts = Artifacts(self.root)
        self.diagnostics: queue.Queue = queue.Queue(maxsize=HANDLER_LIMIT)
        self._diagnostic_lock = threading.Lock()
        self._reporting = False
        self.stage = "C00"

    @staticmethod
    def _read_request(reader, connection):
        """Read a bounded request line within one deadline for the entire message.

        :param typing.BinaryIO reader: The caller's buffered input stream.
        :param socket.socket connection: The Unix socket that supplies the bytes.
        :returns: The request fields and signature decoded from one JSON line.
        :rtype: object
        :raises TimeoutError: The request exceeds the total time allowed.
        :raises ValueError: The message is incomplete, oversized or invalid JSON.
        :raises OSError: The connection fails while receiving bytes.
        """
        # 1. Recalculate the remaining time before each buffered read.
        deadline = time.monotonic() + REQUEST_TIMEOUT
        packet = bytearray()
        while len(packet) < REQUEST_LIMIT:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Request deadline")
            connection.settimeout(remaining)
            data = reader.read1(REQUEST_LIMIT - len(packet))
            if not data:
                break
            packet.extend(data)
            # 2. Decode only a complete message received within the original time budget.
            if b"\n" in data:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Request deadline")
                connection.settimeout(REQUEST_TIMEOUT)
                return json.loads(packet)
        raise ValueError("Incomplete or oversized request")

    def handle(self, reader, writer, connection):
        """Write one challenged response to the connection, redacting all denials.

        Send a fresh challenge, verify one request and dispatch it. Report handled
        protocol, policy and provider failures through a denial without private
        diagnostics.

        :param typing.BinaryIO reader: The caller's binary input stream for this connection.
        :param typing.BinaryIO writer: The caller's binary output stream for this connection.
        :param socket.socket connection: The connected Unix socket for this request.
        :returns: None.
        :rtype: None
        :raises OSError: The challenge or final response cannot reach the peer.
        """
        # 1. Write a random challenge and read one length-limited JSON line.
        connection.settimeout(REQUEST_TIMEOUT)
        nonce = secrets.token_hex(32)
        writer.write(nonce.encode() + b"\n")
        try:
            stage = "L05"
            request, signature = self._read_request(reader, connection)
            # 2. Verify the signature and grant before loading the provider and claim.
            signed = SignedRequest(request)
            stage = "L06"
            grant = signed.authenticate(
                self.installation, nonce, signature, self.jobs.clock()
            )
            stage = "L07"
            provider = Provider(self.installation, signed, grant, self.environment)
            stage = "L08"
            job = Job(self.jobs, signed, provider)
            stage = "L09"
            result = job.dispatch()
            if (
                request[0] == "result"
                and isinstance(result, dict)
                and "artifacts" in result
            ):
                stage = "L10"
                connection.settimeout(120)
                self.artifacts.send(writer, job, result)
                return
            stage = "L11"
            response = Response.encode({"ok": True, "data": result})
        except (
            ValueError,
            TypeError,
            IndexError,
            KeyError,
            OSError,
            subprocess.SubprocessError,
        ) as error:
            # 3. Keep each thread's stage on the host and send only the denial flag.
            if stage == "L09":
                stage = Provider.failure_code(error)
            connection.settimeout(REQUEST_TIMEOUT)
            try:
                writer.write(Response.encode({"ok": False}))
            finally:
                self._enqueue(stage)
            return
        writer.write(response)

    def _enqueue(self, stage):
        """Queue a listener code without waiting for the diagnostic stream.

        :param str stage: The fixed failure code for this connection.
        :returns: None. Drop the code if the queue is full or the writer cannot start.
        :rtype: None
        """
        # 1. Serialize the transition between an idle queue and a single writer.
        with self._diagnostic_lock:
            try:
                self.diagnostics.put_nowait(stage)
            except queue.Full:
                return
            if not self._reporting:
                try:
                    threading.Thread(target=self._drain, daemon=True).start()
                    self._reporting = True
                except RuntimeError:
                    self.diagnostics.get_nowait()
                    self.diagnostics.task_done()

    def _drain(self):
        """Write queued codes on a daemon thread until the queue empties.

        :returns: None after releasing the writer slot.
        :rtype: None
        """
        # 1. Check for an empty queue under the same lock that admits new codes.
        while True:
            with self._diagnostic_lock:
                try:
                    stage = self.diagnostics.get_nowait()
                except queue.Empty:
                    self._reporting = False
                    return
            # 2. Release the lock before writing to a potentially stalled stream.
            try:
                self._report(stage)
            finally:
                self.diagnostics.task_done()

    @staticmethod
    def _report(message):
        """Write a fixed diagnostic to stderr without interrupting a denial.

        :param str message: The local stage message without request or exception data.
        :returns: None.
        :rtype: None
        """
        # 1. Ignore a closed diagnostic stream so the peer still receives its reply.
        try:
            PTColors(stream=sys.stderr).failmsg(message)
        except (OSError, ValueError):
            pass

    def serve(self):
        """Own a single private socket. Never start work on startup or restart.

        Hold the listener lock while serving. Remove the socket on shutdown without
        resuming or cancelling existing jobs.

        :returns: None.
        :rtype: None
        :raises OSError: The policy, listener lock or socket is unavailable.
        :raises KeyboardInterrupt: The foreground operator interrupts the listener.
        """
        # 1. Acquire the listener's file lock before unlinking an existing socket.
        self.stage = "L00"
        address = self.installation.endpoint(os.getuid())
        self.stage = "L01"
        self.installation.private(self.root / "policy.json")
        self.stage = "L02"
        with (address.parent / "listener.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.stage = "L03"
            if address.is_socket():
                address.unlink()
            # 2. Bind the socket, serve requests and unlink the socket on exit.
            with Service(address, self) as service:
                address.chmod(0o622)
                try:
                    # 2.1 Preserve the readiness record for clients that read a pipe.
                    if sys.stdout.isatty():
                        PTColors().infomsg("Operator listening")
                    else:
                        print("Operator listening", flush=True)
                    self.stage = "L04"
                    service.serve_forever()
                finally:
                    address.unlink(missing_ok=True)

    def client(self, request):
        """Print the authorized response for four CLI fields or propagate a denial.

        Sign the challenge with the selected account key and save any verified
        artifacts before printing the response.

        :param list[str] request: The operation, identity, application and job name, in wire
            order.
        :returns: None.
        :rtype: None
        :raises PermissionError: The host identity is unsafe or the listener rejects the
            request.
        :raises ValueError: An identifier, challenge, response or transfer fails validation.
        :raises OSError: A configuration file, socket, result directory or output pipe fails.
        :raises subprocess.SubprocessError: OpenSSH fails to sign the request.
        """
        # 1. Read the host UID and compare it with the socket owner's UID.
        self.stage = "C01"
        signed = SignedRequest(request)
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(AUTH_TIMEOUT + 20)
            self.stage = "C02"
            uid = int(self.installation.private(self.root / "host.uid").read_text())
            self.stage = "C03"
            address = self.installation.endpoint(uid)
            if not address.is_socket() or address.lstat().st_uid != uid:
                raise PermissionError("Invalid listener")
            self.stage = "C04"
            connection.connect(str(address))
            self.stage = "C05"
            stream = connection.makefile("rb")
            nonce = stream.readline(66).decode().strip()
            if not re.fullmatch("[0-9a-f]{64}", nonce):
                raise ValueError("Invalid challenge")
            # 2. Sign the challenge and send the request as a single JSON line.
            self.stage = "C06"
            message = signed.sign(self.installation.home, nonce)
            self.stage = "C07"
            connection.sendall(message)
            self.stage = "C08"
            response = json.loads(stream.readline(LIMIT))
            if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                raise ValueError("Invalid response")
            if not response["ok"]:
                self.stage = "C09"
                raise PermissionError("Denied")
            if "files" in response:
                self.stage = "C10"
                response["data"]["directory"] = self.artifacts.receive(
                    stream, response["files"]
                )
            self.stage = "C11"
            # 3. Flush here so a closed pipe fails inside the guarded output stage.
            try:
                print(json.dumps(response["data"]), flush=True)
            except BrokenPipeError:
                # 3.1 Redirect the failed descriptor before Python flushes again on exit.
                with open(os.devnull, "w") as sink:
                    os.dup2(sink.fileno(), sys.stdout.fileno())
                raise

    def run(self, args):
        """Serve or print one CLI result. Exit with a redacted message on failure.

        Set a private process umask and prepare the account directory. Only the
        single argument start opens a listener.

        :param list[str] args: The arguments following the operator command, without the
            executable name.
        :returns: None.
        :rtype: None
        :raises SystemExit: An interrupt exits with status 130. Handled request failures exit
            with a redacted message.
        """
        # 1. Set the umask to 0077 and check the operator directory's ownership and mode.
        os.umask(0o077)
        self.stage = "C00"
        try:
            self.root.mkdir(mode=0o700, exist_ok=True)
            self.installation.private(self.root)
            # 2. Start the listener for ["start"] and pass all other arguments to the client.
            if args == ["start"]:
                self.serve()
            else:
                self.client(args)
        except KeyboardInterrupt:
            # 3. Report uncertain delivery without logging normal listener shutdown.
            if self.stage in ("C07", "C08", "C09", "C10", "C11"):
                self._report(self.stage)
            sys.exit(130)
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
            # 4. Print only the fixed local stage, even after an uncertain delivery.
            self._report(self.stage)
            sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--supervise":
        Job.supervise(int(sys.argv[2]), sys.stdin.buffer)
    else:
        Operator(Path.home()).run(sys.argv[1:])
