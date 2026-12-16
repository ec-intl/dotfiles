"""Conservative housekeeping for local Docker Desktop Compose tasks."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

CONTEXT = "desktop-linux"
RETENTION = timedelta(hours=6)


def docker(*args):
    """Return stdout from a checked command pinned to the Desktop engine."""
    # 1. Never follow a context switch during a task.
    return subprocess.check_output(
        ["docker", "--context", CONTEXT, *args], text=True
    ).strip()


def local_engine():
    """Return the verified local engine ID or None for other configurations."""
    # 1. Exclude remote hosts and alternate builders before inspecting Docker.
    if os.getenv("DOCKER_HOST") or os.getenv("BUILDX_BUILDER", CONTEXT) != CONTEXT:
        return None
    if (
        subprocess.check_output(["docker", "context", "show"], text=True).strip()
        != CONTEXT
    ):
        return None
    # 2. Match the panel's Desktop socket and disk before any deletion.
    home = Path.home()
    disk = home / "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
    endpoint = docker(
        "context", "inspect", CONTEXT, "--format", "{{.Endpoints.docker.Host}}"
    )
    if endpoint != f"unix://{home}/.docker/run/docker.sock" or not disk.is_file():
        return None
    return docker("info", "--format", "{{.ID}}")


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


def expire_images():
    """Remove only expired images with no container references."""
    # 1. Snapshot candidates once, then recheck identity and all references.
    cutoff = datetime.now(timezone.utc) - RETENTION
    for uid in set(docker("image", "ls", "-aq", "--no-trunc").split()):
        (image,) = json.loads(docker("image", "inspect", uid))
        if image["Id"] != uid or not eligible(image, set(), cutoff):
            continue
        ids = docker("ps", "-aq", "--no-trunc").split()
        if (
            ids
            and uid
            in docker("container", "inspect", "--format", "{{.Image}}", *ids).split()
        ):
            continue
        # 2. Never force deletion or cascade into unreviewed parent images.
        docker("image", "rm", "--no-prune", uid)
        print("Removed unused image", uid, file=sys.stderr)


def disposable(item, run_id):
    """Return whether this checkout owns an exited, unmounted CI service."""
    # 1. Keep mounted data, restarting services and other working directories.
    labels = item["Config"].get("Labels") or {}
    return (
        item["State"]["Status"] == "exited"
        and not item["Mounts"]
        and item["HostConfig"]["RestartPolicy"]["Name"] in ("", "no")
        and labels.get("com.ec-intl.run") == run_id
        and labels.get("com.docker.compose.project.working_dir") == str(Path.cwd())
        and labels.get("com.docker.compose.service") in ("ci-testing", "ci-linting")
    )


def finish(ids, run_id):
    """Keep logs and remove new, unchanged CI containers by immutable ID."""
    # 1. Ignore all containers present before dispatch and any writable changes.
    exited = docker("ps", "-aq", "--no-trunc", "--filter", "status=exited")
    for uid in set(exited.split()).difference(ids):
        if not re.fullmatch(r"[a-f0-9]{64}", uid):
            continue
        (item,) = json.loads(docker("container", "inspect", uid))
        if item["Id"] != uid or not disposable(item, run_id) or docker("diff", uid):
            continue
        # 2. Save diagnostics privately before losing the container log.
        folder = Path.home() / ".local/state/dotfiles/compose"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / f"{uid}.log").open("xb") as log:
            os.fchmod(log.fileno(), 0o600)
            subprocess.run(
                ["docker", "--context", CONTEXT, "logs", uid],
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
            )
        # 3. A restarted or replaced container belongs to another invocation.
        (latest,) = json.loads(docker("container", "inspect", uid))
        if latest == item and not docker("diff", uid):
            docker("container", "rm", uid)


def cleanup(phase, baseline=None):
    """Return a baseline for the entry pass and check it again on exit."""
    # 1. Never clean up an unverified or substituted engine.
    engine = local_engine()
    if not engine:
        return
    if phase == "before":
        expire_images()
        ids = docker("ps", "-aq", "--no-trunc").split()
        print(uuid4().hex + ":" + json.dumps([engine, ids]))
    elif phase == "after":
        # 2. Apply the same image policy even when the task failed.
        run_id, snapshot = baseline.split(":", 1)
        previous, ids = json.loads(snapshot)
        if previous == engine:
            try:
                finish(ids, run_id)
            finally:
                expire_images()


if __name__ == "__main__":
    if sys.argv[1:] == ["before"]:
        cleanup("before")
    elif len(sys.argv) == 3 and sys.argv[1] == "after":
        cleanup("after", sys.argv[2])
    else:
        sys.exit("Expected before or after with a baseline")
