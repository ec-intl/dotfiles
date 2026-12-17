"""Local, signed requests to installed application providers."""

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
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
        # 1. Write the verified bytes to a temporary file and run Python in isolated mode.
        with tempfile.TemporaryFile(
            dir=self.root
        ) as output, tempfile.TemporaryDirectory(dir=self.root) as directory:
            program = Path(directory) / "provider"
            program.write_bytes(self.code)
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(program),
                    verb,
                    self.request.actor,
                    self.request.name,
                    json.dumps(record, separators=(",", ":")),
                ],
                cwd=self.root,
                env=self.env,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                pass_fds=(worker.fileno(),) if worker else (),
                stdout=output,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            # 2. Reject output larger than half the response limit before decoding the JSON.
            if output.tell() > LIMIT // 2:
                raise ValueError("Oversized response")
            output.seek(0)
            return json.load(output)


class JobRegistry:
    """Share worker ownership only among requests to this listener."""

    def __init__(self, installation, clock):
        """Create an empty registry using a callable clock in epoch seconds.

        :param Installation installation: The installation that checks the host account's
            private files.
        :param collections.abc.Callable clock: The clock returning seconds since the Unix
            epoch.
        :returns: None.
        :rtype: None
        """
        # 1. Create a mutex and an empty set of active job keys for this listener.
        self.installation = installation
        self.clock = clock
        self.lock = threading.Lock()
        self.active = set()

    def start(self, job, plan):
        """Return acceptance after reserving a job or release the lock on failure.

        Transfer the lock to the worker on success. A failed start releases the lock
        but retains any durable claim.

        :param Job job: The job to reserve and hand to the worker thread.
        :param dict plan: The provider authorization containing minutes and the plan digest.
        :returns: The local acceptance receipt after the thread starts. Completion requires a status
            check.
        :rtype: dict
        :raises PermissionError: The job is active or recovery is invalid.
        :raises OSError: The lock or durable reservation fails.
        :raises RuntimeError: The worker thread cannot start.
        """
        # 1. Check the active set under the mutex and request a nonblocking file lock.
        with self.lock:
            if job.key in self.active:
                raise PermissionError("Active")
            worker = job.claim.with_suffix(".lock").open("a")
            try:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                job.reserve(plan)
                # 2. Add the job key to the active set and pass the open lock to the worker.
                self.active.add(job.key)
                threading.Thread(
                    target=job.execute, args=(worker,), daemon=True
                ).start()
            except Exception:
                self.active.discard(job.key)
                worker.close()
                raise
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
            with self.claim.open("x") as stream:
                json.dump(self.record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            # 1.1 Call fsync on the parent directory after flushing the new claim file.
            directory = os.open(self.claim.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        elif (
            not self.record
            or self.record["plan"] != plan
            or self.record["deadline"] <= self.registry.clock()
        ):
            raise PermissionError("Invalid recovery")
        # 2. Reject a finished job and mark any other reservation for reconciliation.
        if self.state.exists() and self.state.read_text() == "finished":
            raise PermissionError("Completed")
        self.state.write_text("reconcile")

    def execute(self, worker):
        """Hold the worker lock until the provider exits and persist its recovery status.

        Run only for the remaining time. A timeout, invalid response or I/O failure
        leaves the job subject to reconciliation. Always release its in-memory
        registration.

        :param typing.TextIO worker: The open file object holding the exclusive job lock. This
            method closes it.
        :returns: None.
        :rtype: None
        """
        # 1. Pass the lock and the remaining seconds to the provider before the deadline.
        outcome = "reconcile"
        try:
            with worker:
                remaining = self.record["deadline"] - self.registry.clock()
                if remaining > 0:
                    self.provider.invoke(self.verb, remaining, self.record, worker)
                    outcome = "finished"
                self.state.write_text(outcome)
        except (OSError, ValueError, subprocess.SubprocessError):
            # 1.1 Leave the reconciliation marker in place if execution or the state write fails.
            pass
        finally:
            # 2. Remove the key from the active set under the registry mutex.
            with self.registry.lock:
                self.registry.active.discard(self.key)

    def _phase(self):
        """Return the listener's current phase without assuming a lost worker finished.

        :returns: The active phase, saved checkpoint or reconciliation status.
        :rtype: str
        :raises OSError: The host cannot read an existing checkpoint.
        """
        # 1. Check the active set before reading the saved phase or returning reconcile.
        with self.registry.lock:
            if self.key in self.registry.active:
                return "active"
            if self.state.exists():
                return self.state.read_text()
            return "reconcile"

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
        """Send only individually authorized regular files from the claimed run.

        Write the manifest first, then the file contents in manifest order. The
        receiving client verifies the hashes.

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
        # 1. Check the run path, then collect the size and digest of each regular file.
        manifest = {}
        paths = {}
        root = self.root / job.key[0] / "runs" / job.record["run"]
        if root.resolve(strict=True) != root:
            raise PermissionError("Unsafe artifact root")
        for name, digest in result["artifacts"].items():
            if not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name
            ) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise PermissionError("Invalid artifact")
            path = root / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("Unsafe artifact")
            manifest[name] = [info.st_size, digest]
            paths[name] = path
        # 2. Write the JSON manifest and stream the files in the same order.
        packet = json.dumps({"ok": True, "data": result, "files": manifest}).encode()
        if len(packet) >= LIMIT:
            raise ValueError("Oversized manifest")
        stream.write(packet + b"\n")
        for path in paths.values():
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
                shutil.copyfileobj(source, stream, CHUNK)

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
        self.slots = threading.BoundedSemaphore(16)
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
        connection.settimeout(10)
        nonce = secrets.token_hex(32)
        writer.write(nonce.encode() + b"\n")
        try:
            request, signature = json.loads(reader.readline(4096))
            # 2. Verify the signature and grant before loading the provider and claim.
            signed = SignedRequest(request)
            grant = signed.authenticate(
                self.installation, nonce, signature, self.jobs.clock()
            )
            provider = Provider(self.installation, signed, grant, self.environment)
            job = Job(self.jobs, signed, provider)
            result = job.dispatch()
            if (
                request[0] == "result"
                and isinstance(result, dict)
                and "artifacts" in result
            ):
                connection.settimeout(120)
                self.artifacts.send(writer, job, result)
                return
            response = {"ok": True, "data": result}
        except (
            ValueError,
            TypeError,
            IndexError,
            KeyError,
            OSError,
            subprocess.SubprocessError,
        ):
            # 3. Replace the exception details with a single false status flag.
            response = {"ok": False}
        writer.write(json.dumps(response).encode() + b"\n")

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
        address = self.installation.endpoint(os.getuid())
        self.installation.private(self.root / "policy.json")
        with (address.parent / "listener.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
        :raises OSError: A configuration file, socket or result directory is unavailable.
        :raises subprocess.SubprocessError: OpenSSH fails to sign the request.
        """
        # 1. Read the host UID and compare it with the socket owner's UID.
        signed = SignedRequest(request)
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(AUTH_TIMEOUT + 20)
            uid = int(self.installation.private(self.root / "host.uid").read_text())
            address = self.installation.endpoint(uid)
            if not address.is_socket() or address.lstat().st_uid != uid:
                raise PermissionError("Invalid listener")
            connection.connect(str(address))
            stream = connection.makefile("rb")
            nonce = stream.readline(66).decode().strip()
            if not re.fullmatch("[0-9a-f]{64}", nonce):
                raise ValueError("Invalid challenge")
            # 2. Sign the challenge and send the request as a single JSON line.
            connection.sendall(signed.sign(self.installation.home, nonce))
            response = json.loads(stream.readline(LIMIT))
            if not response["ok"]:
                raise PermissionError("Denied")
            if "files" in response:
                response["data"]["directory"] = self.artifacts.receive(
                    stream, response["files"]
                )
            print(json.dumps(response["data"]))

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
        try:
            self.root.mkdir(mode=0o700, exist_ok=True)
            self.installation.private(self.root)
            # 2. Start the listener for ["start"] and pass all other arguments to the client.
            if args == ["start"]:
                self.serve()
            else:
                self.client(args)
        except KeyboardInterrupt:
            sys.exit(130)
        except (ValueError, OSError, KeyError, subprocess.SubprocessError):
            # 3. Send a fixed diagnostic to stderr without disclosing the exception.
            PTColors(stream=sys.stderr).failmsg(
                "Operator unavailable or request denied. Check status before retrying."
            )
            sys.exit(1)


if __name__ == "__main__":
    Operator(Path.home()).run(sys.argv[1:])
