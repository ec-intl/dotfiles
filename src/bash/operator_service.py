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
import subprocess
import sys
import tempfile
import threading
import time
import stat
import uuid
from pathlib import Path

HOME = Path.home()
ROOT = HOME / ".eci-operator"


def endpoint(uid):
    """Locate the provisioned service owner in the system sticky directory."""
    folder = Path("/tmp") / ("eci-dcpu-" + str(uid))
    if uid == os.getuid():
        try:
            folder.mkdir(mode=0o700)
            folder.chmod(0o711)
        except FileExistsError:
            pass
    if (
        folder.is_symlink()
        or not folder.is_dir()
        or folder.stat().st_uid != uid
        or folder.stat().st_mode & 0o022
    ):
        raise PermissionError("Unexpected service owner")
    return folder / "service.sock"


NAMESPACE = "eci.dcpu.operator.v1"
VERBS = ("check", "submit", "status", "result", "recover")
LIMIT = 65536
LOCK = threading.Lock()
ACTIVE = set()


def validate(request):
    """Reject malformed names and operations before any path construction."""
    if (
        len(request) != 4
        or request[0] not in VERBS
        or not all(re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", item) for item in request)
    ):
        raise ValueError("Invalid operation or identifier")


def private(path):
    """Require a private, owner-controlled directory or regular file."""
    info = path.lstat()
    if (
        path.is_symlink()
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or not (path.is_file() or path.is_dir())
    ):
        raise PermissionError("Unsafe operator path")
    return path


def payload(nonce, request):
    """Bind a single connection challenge to the complete operation."""
    return json.dumps([nonce, request], separators=(",", ":")).encode()


def authenticate(request, nonce, signature):
    """Verify a detached SSH signature and reload operation grants each time."""
    verb, actor, app, _ = request
    policy = json.loads(private(ROOT / "policy.json").read_text())
    grant = policy["operators"][actor]
    if time.time() >= grant["expires"] or verb not in grant["apps"][app]:
        raise PermissionError("Denied")
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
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
            input=payload(nonce, request),
            check=True,
            timeout=5,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={},
        )
    return policy["providers"][app]


class Job:
    """Run only a pinned provider. Providers authorize each job and result."""

    def __init__(self, request, provider):
        """Pin the adapter bytes and bind a stable application/job identity."""
        self.verb, self.actor, app, self.name = request
        self.key = app, self.name
        self.record = None
        self.worker = None
        self.claim = ROOT / (app + "." + self.name + ".claim")
        suffix = ".pyz" if provider.get("format") == "zipapp" else ".py"
        self.code = private(ROOT / (app + suffix)).read_bytes()
        if hashlib.sha256(self.code).hexdigest() != provider["sha256"]:
            raise PermissionError("Unrecognized provider")
        self.env = {"HOME": str(HOME), "PATH": "/usr/bin:/bin"}
        for name in provider.get("environment", []):
            if name in os.environ and re.fullmatch("[A-Z][A-Z0-9_]*", name):
                if name.startswith(("AWS_", "DYLD_", "LD_", "PYTHON", "DOCKER_")):
                    raise PermissionError("Unsafe environment")
                self.env[name] = os.environ[name]

    def invoke(self, verb, timeout):
        """Pass structured arguments without a shell and accept bounded JSON."""
        with tempfile.TemporaryFile(dir=ROOT) as output, tempfile.TemporaryDirectory(
            dir=ROOT
        ) as directory:
            program = Path(directory) / "provider"
            program.write_bytes(self.code)
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(program),
                    verb,
                    self.actor,
                    self.name,
                    json.dumps(self.record, separators=(",", ":")),
                ],
                cwd=ROOT,
                env=self.env,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                pass_fds=(self.worker.fileno(),) if self.worker else (),
                stdout=output,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            if output.tell() > LIMIT // 2:
                raise ValueError("Oversized response")
            output.seek(0)
            return json.load(output)

    def execute(self):
        """Keep the worker lock through child exit, even if the listener dies."""
        outcome = "reconcile"
        try:
            remaining = self.record["deadline"] - time.time()
            if remaining > 0:
                self.invoke(self.verb, remaining)
                outcome = "finished"
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.worker:
                self.claim.with_suffix(".state").write_text(outcome)
            with LOCK:
                ACTIVE.discard(self.key)

    def dispatch(self):
        """Keep an irreversible job claim across restarts and failed responses."""
        if self.claim.exists():
            self.record = json.loads(private(self.claim).read_text())
        if self.verb in ("status", "result", "check"):
            result = self.invoke(self.verb, 600)
            if self.verb == "status" and self.record:
                state = self.claim.with_suffix(".state")
                with LOCK:
                    phase = (
                        "active"
                        if self.key in ACTIVE
                        else (state.read_text() if state.exists() else "reconcile")
                    )
                return {"provider": result, "execution": phase}
            return result
        plan = self.invoke("authorize-" + self.verb, 600)
        minutes = plan["minutes"]
        if (
            set(plan) != {"minutes", "digest"}
            or type(minutes) is not int
            or not 1 <= minutes <= 525600
            or not re.fullmatch("[0-9a-f]{64}", plan["digest"])
        ):
            raise ValueError("Invalid authorization")
        with LOCK:
            if self.key in ACTIVE:
                raise PermissionError("Active")
            self.worker = self.claim.with_suffix(".lock").open("a")
            try:
                fcntl.flock(self.worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if self.verb == "submit":
                    self.record = {
                        "plan": plan,
                        "run": str(uuid.uuid4()),
                        "deadline": time.time() + minutes * 60,
                    }
                    with self.claim.open("x") as stream:
                        json.dump(self.record, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    directory = os.open(ROOT, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                elif (
                    not self.record
                    or self.record["plan"] != plan
                    or self.record["deadline"] <= time.time()
                ):
                    raise PermissionError("Invalid recovery")
                state = self.claim.with_suffix(".state")
                if state.exists() and state.read_text() == "finished":
                    raise PermissionError("Completed")
                state.write_text("reconcile")
                ACTIVE.add(self.key)
                threading.Thread(target=self.execute, daemon=True).start()
            except Exception:
                ACTIVE.discard(self.key)
                self.worker.close()
                raise
        return {"state": "accepted"}


def transfer(stream, job, result):
    """Send only individually authorized regular files from the claimed run."""
    manifest = {}
    paths = {}
    root = ROOT / job.key[0] / "runs" / job.record["run"]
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
    packet = json.dumps({"ok": True, "data": result, "files": manifest}).encode()
    if len(packet) >= LIMIT:
        raise ValueError("Oversized manifest")
    stream.write(packet + b"\n")
    for path in paths.values():
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            shutil.copyfileobj(source, stream, 1048576)


def receive(stream, manifest):
    """Verify every byte before exposing a fresh, private result directory."""
    with tempfile.TemporaryDirectory(dir=ROOT) as staging:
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
                    data = stream.read(min(size, 1048576))
                    if not data:
                        raise ValueError("Incomplete artifact")
                    output.write(data)
                    value.update(data)
                    size -= len(data)
            if value.hexdigest() != digest:
                raise ValueError("Artifact mismatch")
        target = ROOT / ("results-" + secrets.token_hex(12))
        folder.rename(target)
        return str(target)


class Handler(socketserver.StreamRequestHandler):
    """Use one unpredictable server challenge and one request per connection."""

    def handle(self):
        """Reject invalid or replayed requests without forwarding diagnostics."""
        self.connection.settimeout(10)
        nonce = secrets.token_hex(32)
        self.wfile.write(nonce.encode() + b"\n")
        try:
            request, signature = json.loads(self.rfile.readline(4096))
            validate(request)
            provider = authenticate(request, nonce, signature)
            job = Job(request, provider)
            result = job.dispatch()
            if (
                request[0] == "result"
                and isinstance(result, dict)
                and "artifacts" in result
            ):
                self.connection.settimeout(120)
                transfer(self.wfile, job, result)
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
            response = {"ok": False}
        self.wfile.write(json.dumps(response).encode() + b"\n")


class Service(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Keep status available during independent long operations."""

    daemon_threads = True
    slots = threading.BoundedSemaphore(16)

    def process_request(self, request, client_address):
        """Bound concurrent signers and release overload without allocating threads."""
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        """Release one connection slot even on a broken transport."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        """Discard transport failures without recording private request data."""


def serve():
    """Own a single private socket. Never start work on startup or restart."""
    address = endpoint(os.getuid())
    private(ROOT / "policy.json")
    with (address.parent / "listener.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if address.is_socket():
            address.unlink()
        with Service(str(address), Handler) as service:
            address.chmod(0o622)
            try:
                print("Operator listening", flush=True)
                service.serve_forever()
            finally:
                address.unlink(missing_ok=True)


def client(request):
    """Sign with a session-specific identity and print only permitted results."""
    validate(request)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(620)
        uid = int(private(ROOT / "host.uid").read_text())
        address = endpoint(uid)
        if not address.is_socket() or address.lstat().st_uid != uid:
            raise PermissionError("Invalid listener")
        connection.connect(str(address))
        stream = connection.makefile("rb")
        nonce = stream.readline(66).decode().strip()
        if not re.fullmatch("[0-9a-f]{64}", nonce):
            raise ValueError("Invalid challenge")
        signature = subprocess.check_output(
            [
                "/usr/bin/ssh-keygen",
                "-Y",
                "sign",
                "-f",
                str(HOME / ".ssh" / ("eci-" + request[1])),
                "-n",
                NAMESPACE,
            ],
            input=payload(nonce, request),
            timeout=9,
            stderr=subprocess.DEVNULL,
        )
        message = [request, base64.b64encode(signature).decode()]
        connection.sendall(json.dumps(message).encode() + b"\n")
        response = json.loads(stream.readline(LIMIT))
        if not response["ok"]:
            raise PermissionError("Denied")
        if "files" in response:
            response["data"]["directory"] = receive(stream, response["files"])
        print(json.dumps(response["data"]))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        ROOT.mkdir(mode=0o700, exist_ok=True)
        private(ROOT)
        if sys.argv[1:] == ["start"]:
            serve()
        else:
            client(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, KeyError, subprocess.SubprocessError):
        sys.exit(
            "Operator unavailable or request denied. Check status before retrying."
        )
