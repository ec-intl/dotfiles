"""Conservative housekeeping for local Docker Desktop Compose tasks."""

import json
import os
import re
import subprocess
import sys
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
                "operator",
                "release",
                "restore",
                "protected",
            )
        ):
            return False
        # 3. Keep ambiguous service images and multiply tagged images for review.
        service = labels.get("com.docker.compose.service", "")
        if service and not service.startswith("ci-"):
            return False
        if re.search(r"(^|[-/:_. ])(prod|bak|stable|live)([-/:_. ]|$)", metadata):
            return False
        return len(tags) <= 1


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
        """Return whether this checkout owns an exited, unmounted CI service."""
        # 1. Keep mounted data, restarting services and other working directories.
        labels = item["Config"].get("Labels") or {}
        return (
            item["State"]["Status"] == "exited"
            and not item["Mounts"]
            and item["HostConfig"]["RestartPolicy"]["Name"] in ("", "no")
            and labels.get("com.ec-intl.run") == run_id
            and labels.get("com.docker.compose.project.working_dir")
            == str(self.directory)
            and labels.get("com.docker.compose.service") in ("ci-testing", "ci-linting")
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
        """Run the phase selected by the command arguments or exit on misuse."""
        # 1. Only the entry pass provides a token to the shell.
        if arguments == ["before"]:
            baseline = self.before()
            if baseline:
                print(baseline)
        elif len(arguments) == 2 and arguments[0] == "after":
            self.after(arguments[1])
        else:
            sys.exit("Expected before or after with a baseline")


if __name__ == "__main__":
    ComposeCleanup(DockerDesktop(), ImageRetention(), Path.cwd()).dispatch(sys.argv[1:])
