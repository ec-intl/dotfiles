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

# Protocol v1 signs compact JSON and caps the response header at 64 KiB.
NAMESPACE = "eci.dcpu.operator.v1"
VERBS = ("check", "submit", "status", "result", "recover")
LIMIT = 65536
CHUNK = 1024 * 1024
AUTH_TIMEOUT = 600


class Installation:
    """Resolve the host or client's private files independently of the caller's cwd."""

    def __init__(self, home):
        """Bind the account's home path without touching its files."""
        # 1. Keep each installation's policy, results and claims together.
        self.home = home
        self.root = home / ".eci-operator"

    @staticmethod
    def endpoint(uid):
        """Return the socket path for a numeric UID or reject an unsafe owner."""
        # 1. Only the owner can provision the traversable socket directory.
        folder = Path("/tmp") / ("eci-dcpu-" + str(uid))
        if uid == os.getuid():
            try:
                folder.mkdir(mode=0o700)
                folder.chmod(0o711)
            except FileExistsError:
                pass
        # 2. Reject links and directories that another account can replace.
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
        """Return the path or raise PermissionError for shared or foreign files."""
        # 1. Inspect the directory entry itself before following any path.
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
        """Reject unsafe identifiers before constructing paths or signing bytes."""
        # 1. The wire order is part of the signature contract.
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
        """Return the exact bytes covered by a challenge and all four request fields."""
        # 1. Use one canonical representation for both signing and verification.
        return json.dumps([nonce, self.fields], separators=(",", ":")).encode()

    def sign(self, home, nonce):
        """Return the signed request line or propagate a failed SSH signing attempt."""
        # 1. Use the named account key without accepting a caller-supplied path.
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
        # 2. Encode the detached signature for the single-line protocol.
        message = [self.fields, base64.b64encode(signature).decode()]
        return json.dumps(message).encode() + b"\n"

    def authenticate(self, installation, nonce, signature, now):
        """Return the current provider grant or reject an expired or invalid proof."""
        # 1. Reload policy for every connection so revocations take effect immediately.
        root = installation.root
        verb, actor, app, _ = self.fields
        policy = json.loads(installation.private(root / "policy.json").read_text())
        grant = policy["operators"][actor]
        if now >= grant["expires"] or verb not in grant["apps"][app]:
            raise PermissionError("Denied")
        # 2. Trust only the key assigned to this actor in this policy.
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            signer = Path(tmp) / "signer"
            key = grant["key"]
            if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", key):
                raise ValueError("Invalid public key")
            signer.write_text(actor + " " + key + "\n")
            proof = Path(tmp) / "proof"
            proof.write_bytes(base64.b64decode(signature, validate=True))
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
        """Pin the approved provider bytes and filter the host environment or deny access."""
        # 1. Resolve only the authenticated application's configured package.
        self.root = installation.root
        self.request = request
        app = request.app
        suffix = ".pyz" if provider.get("format") == "zipapp" else ".py"
        self.code = installation.private(self.root / (app + suffix)).read_bytes()
        if hashlib.sha256(self.code).hexdigest() != provider["sha256"]:
            raise PermissionError("Unrecognized provider")
        # 2. Exclude credentials and loader overrides from inherited variables.
        self.env = {"HOME": str(installation.home), "PATH": "/usr/bin:/bin"}
        for name in provider.get("environment", []):
            if name in environment and re.fullmatch("[A-Z][A-Z0-9_]*", name):
                if name in ("HOME", "PATH") or name.startswith(
                    ("AWS_", "DYLD_", "LD_", "PYTHON", "DOCKER_")
                ):
                    raise PermissionError("Unsafe environment")
                self.env[name] = environment[name]

    def invoke(self, verb, timeout, record, worker=None):
        """Return bounded JSON for a claim. Propagate process failures and timeouts in seconds."""
        # 1. Execute the verified snapshot in isolation without a shell.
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
            # 2. Reserve half the response envelope for metadata.
            if output.tell() > LIMIT // 2:
                raise ValueError("Oversized response")
            output.seek(0)
            return json.load(output)


class JobRegistry:
    """Share worker ownership only among requests to this listener."""

    def __init__(self, installation, clock):
        """Create an empty registry using a callable clock in epoch seconds."""
        # 1. File claims outlive the listener. In-memory locks do not.
        self.installation = installation
        self.clock = clock
        self.lock = threading.Lock()
        self.active = set()

    def start(self, job, plan):
        """Return acceptance after reserving a job or release the lock on failure."""
        # 1. Serialize the transition from a free job to an inherited file lock.
        with self.lock:
            if job.key in self.active:
                raise PermissionError("Active")
            worker = job.claim.with_suffix(".lock").open("a")
            try:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                job.reserve(plan)
                # 2. Register before spawning so a concurrent request cannot race us.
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
        """Load the existing private claim, if any, for this verified provider."""
        # 1. Key claims by application and job, independently of the requesting actor.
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
        """Persist a new claim or reject recovery of a changed, expired or finished run."""
        # 1. Only a new submission gets a UUID and a deadline.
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
            # 1.1 Flush the directory entry before the worker can act.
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
        # 2. Preserve an ambiguous outcome until the worker confirms completion.
        if self.state.exists() and self.state.read_text() == "finished":
            raise PermissionError("Completed")
        self.state.write_text("reconcile")

    def execute(self, worker):
        """Hold the worker lock until the provider exits and persist its recovery status."""
        # 1. Pass the lock to the child so a listener restart cannot duplicate work.
        outcome = "reconcile"
        try:
            with worker:
                remaining = self.record["deadline"] - self.registry.clock()
                if remaining > 0:
                    self.provider.invoke(self.verb, remaining, self.record, worker)
                    outcome = "finished"
                self.state.write_text(outcome)
        except (OSError, ValueError, subprocess.SubprocessError):
            # 1.1 The durable reservation already says reconcile on failure.
            pass
        finally:
            # 2. Even a failed disk write must release in-memory ownership.
            with self.registry.lock:
                self.registry.active.discard(self.key)

    def _phase(self):
        """Return the listener's current phase without assuming a lost worker finished."""
        # 1. Prefer a live worker to a checkpoint that it might still update.
        with self.registry.lock:
            if self.key in self.registry.active:
                return "active"
            if self.state.exists():
                return self.state.read_text()
            return "reconcile"

    def dispatch(self):
        """Return a provider response or schedule one authorized worker. Reject malformed plans."""
        # 1. Queries never reserve work or extend an existing deadline.
        if self.verb in ("status", "result", "check"):
            result = self.provider.invoke(self.verb, AUTH_TIMEOUT, self.record)
            if self.verb == "status" and self.record:
                return {"provider": result, "execution": self._phase()}
            return result
        # 2. Require a digest and an explicit duration of at most one year.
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
        """Use the account's private operator directory for all transfers."""
        # 1. Resolve both staging and publication under the same filesystem.
        self.root = root

    def send(self, stream, job, result):
        """Send only individually authorized regular files from the claimed run."""
        # 1. Check names, hashes and file types before advertising any bytes.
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
        # 2. Send sizes and digests first so the client can detect truncation.
        packet = json.dumps({"ok": True, "data": result, "files": manifest}).encode()
        if len(packet) >= LIMIT:
            raise ValueError("Oversized manifest")
        stream.write(packet + b"\n")
        for path in paths.values():
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
                shutil.copyfileobj(source, stream, CHUNK)

    def receive(self, stream, manifest):
        """Verify every byte before exposing a fresh, private result directory."""
        # 1. Fail closed on malformed sizes, short reads or mismatched checksums.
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
            # 2. Return a new directory only after every file passes verification.
            target = self.root / ("results-" + secrets.token_hex(12))
            folder.rename(target)
            return str(target)


class Handler(socketserver.StreamRequestHandler):
    """Adapt the Unix socket streams to the operator protocol."""

    def handle(self):
        """Process one request. Let the server close a broken transport."""
        # 1. Share this listener's registry across its connection threads.
        self.server.operator.handle(self.rfile, self.wfile, self.connection)


class Service(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Keep status available during independent long operations."""

    daemon_threads = True

    def __init__(self, address, operator):
        """Bind a Unix socket for this operator or propagate the bind error."""
        # 1. Bound simultaneous SSH checks independently for each listener.
        self.slots = threading.BoundedSemaphore(16)
        self.operator = operator
        super().__init__(str(address), Handler)

    def process_request(self, request, client_address):
        """Bound concurrent signers and release overload without allocating threads."""
        # 1. Refuse overload before allocating another thread.
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            # 2. Transfer ownership of the slot only after threading succeeds.
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        """Release one connection slot even on a broken transport."""
        try:
            # 1. Release capacity on both normal and exceptional exits.
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        """Discard transport failures without recording private request data."""
        # 1. Suppress the default traceback on the host terminal.
        return None


class Operator:
    """Connect installed command dispatch to a single account and its job registry."""

    def __init__(self, home, clock=time.time, environment=None):
        """Bind the home path, seconds clock and optional host environment for this session."""
        # 1. Keep the host and each independent client isolated.
        self.installation = Installation(home)
        self.root = self.installation.root
        self.environment = os.environ if environment is None else environment
        self.jobs = JobRegistry(self.installation, clock)
        self.artifacts = Artifacts(self.root)

    def handle(self, reader, writer, connection):
        """Write one challenged response to the connection, redacting all denials."""
        # 1. Issue a fresh challenge before reading a bounded request.
        connection.settimeout(10)
        nonce = secrets.token_hex(32)
        writer.write(nonce.encode() + b"\n")
        try:
            request, signature = json.loads(reader.readline(4096))
            # 2. Authenticate before constructing any provider or reading any claim.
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
            # 3. Keep private diagnostics out of the signed client protocol.
            response = {"ok": False}
        writer.write(json.dumps(response).encode() + b"\n")

    def serve(self):
        """Own a single private socket. Never start work on startup or restart."""
        # 1. Acquire ownership before replacing a stale socket.
        address = self.installation.endpoint(os.getuid())
        self.installation.private(self.root / "policy.json")
        with (address.parent / "listener.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if address.is_socket():
                address.unlink()
            # 2. Serve only incoming requests and remove the socket on shutdown.
            with Service(address, self) as service:
                address.chmod(0o622)
                try:
                    print("Operator listening", flush=True)
                    service.serve_forever()
                finally:
                    address.unlink(missing_ok=True)

    def client(self, request):
        """Print the authorized response for four CLI fields or propagate a denial."""
        # 1. Validate local identifiers before connecting to the provisioned UID.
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
            # 2. Respond only to a well-formed challenge from the trusted socket.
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
        """Serve or print one CLI result. Exit with a redacted message on failure."""
        # 1. Protect newly created policy state before serving or connecting.
        os.umask(0o077)
        try:
            self.root.mkdir(mode=0o700, exist_ok=True)
            self.installation.private(self.root)
            # 2. Only the exact start command may bind a listener.
            if args == ["start"]:
                self.serve()
            else:
                self.client(args)
        except KeyboardInterrupt:
            sys.exit(130)
        except (ValueError, OSError, KeyError, subprocess.SubprocessError):
            sys.exit(
                "Operator unavailable or request denied. Check status before retrying."
            )


if __name__ == "__main__":
    Operator(Path.home()).run(sys.argv[1:])
