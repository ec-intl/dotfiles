"""Conservative housekeeping for local Docker Desktop Compose tasks."""

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

CONTEXT = "desktop-linux"
RETENTION = timedelta(hours=6)


@dataclass(frozen=True)
class DockerDesktop:
    """Pin Docker operations to a single local context."""

    context: str = CONTEXT

    def run(self, *args):
        """Return stdout from a checked command pinned to the Desktop engine."""
        # 1. Never follow a context switch during a task.
        return subprocess.check_output(
            ["docker", "--context", self.context, *args], text=True
        ).strip()

    def local_engine(self):
        """Return the verified local engine ID or None for other configurations."""
        # 1. Exclude remote hosts and alternate builders before inspecting Docker.
        if (
            os.getenv("DOCKER_HOST")
            or os.getenv("BUILDX_BUILDER", self.context) != self.context
        ):
            return None
        if (
            subprocess.check_output(["docker", "context", "show"], text=True).strip()
            != self.context
        ):
            return None
        # 2. Match the panel's Desktop socket and disk before any deletion.
        home = Path.home()
        disk = home / "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
        endpoint = self.run(
            "context", "inspect", self.context, "--format", "{{.Endpoints.docker.Host}}"
        )
        if endpoint != f"unix://{home}/.docker/run/docker.sock" or not disk.is_file():
            return None
        return self.run("info", "--format", "{{.ID}}")

    def save_logs(self, uid, stream):
        """Write both log streams for container uid to the open binary stream."""
        # 1. A failed read must stop removal.
        subprocess.run(
            ["docker", "--context", self.context, "logs", uid],
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=True,
        )


@dataclass(frozen=True)
class ImageRetention:
    """Apply the minimum image age and protect deployment assets."""

    age: timedelta = RETENTION

    def cutoff(self, now):
        """Return the exclusive expiry boundary for the supplied UTC instant."""
        # 1. Use a single boundary throughout each inventory pass.
        return now - self.age

    @staticmethod
    def eligible(image, references, cutoff):
        """Return whether an inspected image predates cutoff and has no protected use."""
        # 1. Docker records creation in UTC, sometimes with nanosecond precision.
        stamp = image["Created"].replace("Z", "+00:00")
        created = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", stamp))
        if (
            created.year == 1
            or created.tzinfo is None
            or created >= cutoff
            or image["Id"] in references
        ):
            return False
        # 2. Check every alias and label so a second tag cannot hide a backup.
        labels = image["Config"].get("Labels") or {}
        tags = image.get("RepoTags") or []
        names = tags + (image.get("RepoDigests") or [])
        metadata = " ".join(names + list(labels) + list(labels.values())).lower()
        if any(
            word in metadata
            for word in (
                "backup",
                "rollback",
                "snapshot",
                "archive",
                "preserve",
                "keep",
                "production",
                "deploy",
                "release",
                "restore",
                "protected",
            )
        ):
            return False
        # 3. Preserve registry images and named images without a CI owner.
        if image.get("RepoDigests"):
            return False
        service = labels.get("com.docker.compose.service", "")
        if (service or tags) and service not in CI_SERVICES:
            return False
        if re.search(r"(^|[-/:_. ])(prod|bak|stable|live)([-/:_. ]|$)", metadata):
            return False
        return len(tags) <= 1


CI_SERVICES = ("ci-testing", "ci-linting", "ci-docs")
RUN_LABEL = "com.ec-intl.run"


@dataclass
class ComposeCleanup:
    """Coordinate image retention and per-invocation container ownership."""

    client: DockerDesktop
    policy: ImageRetention
    directory: Path

    def expire_images(self):
        """Remove only expired images with no container references."""
        # 1. Snapshot candidates once, then recheck identity and all references.
        cutoff = self.policy.cutoff(datetime.now(timezone.utc))
        for uid in set(self.client.run("image", "ls", "-aq", "--no-trunc").split()):
            (image,) = json.loads(self.client.run("image", "inspect", uid))
            if image["Id"] != uid or not self.policy.eligible(image, set(), cutoff):
                continue
            ids = self.client.run("ps", "-aq", "--no-trunc").split()
            if (
                ids
                and uid
                in self.client.run(
                    "container", "inspect", "--format", "{{.Image}}", *ids
                ).split()
            ):
                continue
            # 2. Never force deletion or cascade into unreviewed parent images.
            self.client.run("image", "rm", "--no-prune", uid)
            print("Removed unused image", uid, file=sys.stderr)

    def disposable(self, item, run_id):
        """Check an inspected container before considering it for removal.

        :param dict item: The container record from Docker inspect.
        :param str run_id: The current invocation's ownership token.
        :returns: Whether the stopped CI service meets the ownership and mount checks.
        :rtype: bool
        :raises KeyError: A required inspection field is missing.
        """
        # 1. Keep mounted data, restarting services and other working directories.
        labels = item["Config"].get("Labels") or {}
        return (
            item["State"]["Status"] == "exited"
            and not item["Mounts"]
            and item["HostConfig"]["RestartPolicy"]["Name"] in ("", "no")
            and labels.get(RUN_LABEL) == run_id
            and labels.get("com.docker.compose.project.working_dir")
            == str(self.directory)
            and labels.get("com.docker.compose.service") in CI_SERVICES
        )

    def finish(self, ids, run_id):
        """Keep logs and remove new, unchanged CI containers by immutable ID."""
        # 1. Ignore all containers present before dispatch and any writable changes.
        exited = self.client.run("ps", "-aq", "--no-trunc", "--filter", "status=exited")
        for uid in set(exited.split()).difference(ids):
            if not re.fullmatch(r"[a-f0-9]{64}", uid):
                continue
            (item,) = json.loads(self.client.run("container", "inspect", uid))
            if (
                item["Id"] != uid
                or not self.disposable(item, run_id)
                or self.client.run("diff", uid)
            ):
                continue
            # 2. Save diagnostics privately before losing the container log.
            folder = Path.home() / ".local/state/dotfiles/compose"
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (folder / f"{uid}.log").open("xb") as log:
                os.fchmod(log.fileno(), 0o600)
                self.client.save_logs(uid, log)
            # 3. A restarted or replaced container belongs to another invocation.
            (latest,) = json.loads(self.client.run("container", "inspect", uid))
            if latest == item and not self.client.run("diff", uid):
                self.client.run("container", "rm", uid)

    def _sources(self, args):
        """Resolve Compose's file list without writing its environment to disk.

        :param list[str] args: The Compose command with its context and profile.
        :returns: The selected paths in merge order, or an empty list for stdin
            or an unknown configuration.
        :rtype: list[str]
        :raises subprocess.CalledProcessError: Compose cannot read the project.
        :raises OSError: The host cannot run Compose or inspect the paths.
        """
        # 1. Let Compose resolve exported settings and .env interpolation together.
        environment = subprocess.check_output(
            args + ["config", "--environment"], stdin=subprocess.DEVNULL, text=True
        )
        settings = dict(
            line.split("=", 1)
            for line in environment.splitlines()
            if line.startswith(("COMPOSE_FILE=", "COMPOSE_PATH_SEPARATOR="))
        )
        files = settings.get("COMPOSE_FILE")
        if files:
            sources = files.split(settings.get("COMPOSE_PATH_SEPARATOR") or os.pathsep)
            return [] if "-" in sources else sources

        # 2. Check default names in the checkout when Compose omits COMPOSE_FILE.
        sources = []
        for suffix in ("", ".override"):
            options = (
                self.directory / f"{base}{suffix}.{ext}"
                for base in ("compose", "docker-compose")
                for ext in ("yaml", "yml")
            )
            path = next((p for p in options if p.is_file()), None)
            if path:
                sources.append(str(path))
        return sources

    def _override(self, args, task, run_id, overlay):
        """Add a private label file only if it changes nothing else.

        :param list[str] args: The Compose command with its context and profile.
        :param str task: The matching CI profile and service name.
        :param str run_id: The current invocation's ownership token.
        :param pathlib.Path overlay: The temporary file for the label alone.
        :returns: Compose file arguments, or an empty list to use normal discovery.
        :rtype: list[str]
        :raises OSError: The host cannot launch Docker or write the label file.
        """
        # 1. Preserve existing containers, mounted services and explicit owners.
        try:
            sources = self._sources(args)
            if not sources:
                return []
            config = ["config", "--format", "json"]
            original = json.loads(subprocess.check_output(args + config))
            service = original["services"][task]
            if service.get("volumes") or self.client.run(
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={original['name']}",
                "--filter",
                f"label=com.docker.compose.service={task}",
            ):
                return []
            existing = service.setdefault("labels", {})
            if existing.get(RUN_LABEL, run_id) != run_id:
                return []

            # 2. Compare both resolved models in memory after adding only our label.
            labels = {RUN_LABEL: run_id}
            existing.update(labels)
            overlay.write_text(json.dumps({"services": {task: {"labels": labels}}}))
            flags = [arg for path in sources + [str(overlay)] for arg in ("-f", path)]
            candidate = json.loads(subprocess.check_output(args + flags + config))
            return flags if original == candidate else []
        except (KeyError, ValueError, subprocess.CalledProcessError):
            # 3. Let the foreground command report an unsupported configuration.
            return []

    def profile(self, task, operation, run_id):
        """Run a managed CI profile without replacing retained containers.

        :param str task: The CI profile and service name.
        :param str operation: Use up-build to build before starting, or up to start.
        :param str run_id: The ownership token from the entry hook.
        :returns: The Compose exit status or the shell status for a signal.
        :rtype: int
        :raises OSError: The host cannot manage the temporary file or run Docker.
        """
        # 1. Protect existing containers even if discovery fails or another run starts.
        args = [
            "docker",
            "--context",
            self.client.context,
            "compose",
            "--profile",
            task,
        ]
        up = ["up", "--no-recreate"]
        if operation == "up-build":
            up.append("--build")
        with tempfile.TemporaryDirectory() as folder:
            flags = self._override(args, task, run_id, Path(folder) / "run.json")
            status = subprocess.call(args + flags + up)
        # 2. Python negates the signal number. Shells add it to 128.
        return 128 - status if status < 0 else status

    def before(self):
        """Return the run token and engine snapshot, or None outside Desktop."""
        # 1. Verify the engine before expiring images or recording container IDs.
        engine = self.client.local_engine()
        if not engine:
            return None
        self.expire_images()
        ids = self.client.run("ps", "-aq", "--no-trunc").split()
        return uuid4().hex + ":" + json.dumps([engine, ids])

    def after(self, baseline):
        """Use the entry snapshot to clean up only on the original engine."""
        # 1. Leave all resources intact if the engine has changed.
        engine = self.client.local_engine()
        if not engine:
            return
        run_id, snapshot = baseline.split(":", 1)
        previous, ids = json.loads(snapshot)
        if previous != engine:
            return
        # 2. Repeat image expiry even if container cleanup failed.
        try:
            self.finish(ids, run_id)
        finally:
            self.expire_images()

    def dispatch(self, arguments):
        """Run the requested cleanup hook or foreground CI profile.

        :param list[str] arguments: The phase and its baseline or profile arguments.
        :returns: None after the entry or exit hook.
        :rtype: None
        :raises SystemExit: The arguments are invalid or the profile finished.
        :raises KeyError: A profile lacks the entry hook's ownership token.
        :raises OSError: Docker or the local filesystem fails.
        :raises subprocess.CalledProcessError: A cleanup command fails.
        :raises ValueError: Docker or the entry hook supplied an invalid snapshot.
        """
        # 1. Only the entry pass provides a token to the shell.
        if arguments == ["before"]:
            baseline = self.before()
            if baseline:
                print(baseline)
        elif (
            len(arguments) == 3
            and arguments[0] == "profile"
            and arguments[1] in CI_SERVICES
            and arguments[2] in ("up", "up-build")
        ):
            sys.exit(
                self.profile(
                    arguments[1], arguments[2], os.environ["ECI_COMPOSE_RUN_ID"]
                )
            )
        elif len(arguments) == 2 and arguments[0] == "after":
            self.after(arguments[1])
        else:
            sys.exit("Expected before, profile SERVICE OPERATION or after BASELINE")


if __name__ == "__main__":
    ComposeCleanup(DockerDesktop(), ImageRetention(), Path.cwd()).dispatch(sys.argv[1:])
