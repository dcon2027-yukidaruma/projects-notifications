"""Repeatable, immutable release deployment as the existing service user.

No credentials are created or copied. The private bindings and current config
stay on the VM. Host is the OS/API boundary used by integration/E2E fixtures.
"""

from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
import zipfile

SERVICE = "dcon-projects.service"


class Blocked(ValueError):
    pass


def require(value, reason):
    if not value:
        raise Blocked(reason)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def atomic(path, data):
    path = Path(path)
    require(not path.is_symlink(), "symlink_private_file")
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def verify(root):
    root = Path(root).resolve()
    manifest = read(root / "RELEASE-MANIFEST.json")
    require(re.fullmatch(r"[0-9a-f]{40}", manifest.get("commit", "")), "invalid_source_commit")
    for name, expected in manifest["files"].items():
        relative = PurePosixPath(name)
        require(
            not relative.is_absolute() and ".." not in relative.parts and "\\" not in name,
            "invalid_release_path",
        )
        path = root / name
        require(
            not path.is_symlink() and path.resolve().is_relative_to(root) and path.is_file(),
            "invalid_release_file",
        )
        require(digest(path.read_bytes()) == expected, "release_hash_mismatch")
    return manifest


def extract(archive, parent, expected):
    require(re.fullmatch(r"[0-9a-f]{64}", expected or ""), "sha256_required")
    require(digest(Path(archive).read_bytes()) == expected, "archive_sha256_mismatch")
    temporary = Path(parent) / (".stage-" + uuid.uuid4().hex)
    temporary.mkdir(mode=0o700, parents=True)
    try:
        with zipfile.ZipFile(archive) as bundle:
            total = 0
            seen = set()
            for item in bundle.infolist():
                relative = PurePosixPath(item.filename)
                require(
                    not relative.is_absolute()
                    and ".." not in relative.parts
                    and ":" not in item.filename
                    and "\\" not in item.filename
                    and item.filename not in seen,
                    "invalid_archive_path",
                )
                require((item.external_attr >> 16) & 0o170000 != 0o120000, "archive_symlink")
                total += item.file_size
                require(total < 100_000_000, "archive_size_limit")
                seen.add(item.filename)
                path = temporary / item.filename
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not item.is_dir():
                    atomic(path, bundle.read(item))
        manifest = verify(temporary)
        target = Path(parent) / manifest["commit"]
        if target.exists():
            require(verify(target) == manifest, "commit_release_conflict")
            shutil.rmtree(temporary)
        else:
            temporary.rename(target)
        return target, manifest
    except BaseException:
        if temporary.exists():
            shutil.rmtree(temporary)
        raise


def point(pointer, target):
    temporary = pointer.with_name("." + pointer.name + "." + uuid.uuid4().hex)
    try:
        temporary.symlink_to(target, target_is_directory=True)
        os.replace(temporary, pointer)
    finally:
        if temporary.is_symlink():
            temporary.unlink()


class Host:
    def __init__(self, home=None):
        self.home = Path.home() if home is None else Path(home)

    def command(self, args, record=None):
        result = subprocess.run(args, capture_output=True, timeout=180)
        if record:
            atomic(record, result.stdout + result.stderr)
        require(result.returncode == 0, "command_failed_" + Path(args[0]).name)
        return result.stdout.decode("utf-8", errors="replace")

    def service(self, action):
        return self.command(["systemctl", "--user", action, SERVICE])

    @contextmanager
    def deployment_lock(self, base):
        import fcntl

        path = base / "release.lock"
        require(not path.is_symlink(), "deployment_lock_symlink")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def lock(self, state):
        import fcntl

        path = state / "run.lock"
        require(not path.is_symlink(), "state_lock_symlink")
        with path.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def pointer(self, pointer):
        require(pointer.is_symlink(), "current_pointer_not_symlink")
        return pointer.resolve(strict=True)

    def swap(self, pointer, target):
        point(pointer, target)

    def verify_connection(self, release, config, private, operation):
        output = self.command(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--wait",
                "--pipe",
                "--collect",
                "--unit=projects-release-check-" + uuid.uuid4().hex[:12],
                "--property=EnvironmentFile=" + str(private / "runtime.env"),
                "--property=UMask=0077",
                "/usr/bin/python3",
                "-B",
                str(release / "runtime/launch.py"),
                "--private-bindings",
                str(private / "bindings.json"),
                "--release-root",
                str(release),
                "--config",
                str(config),
                "--verify-connection",
            ],
            operation / "connection-check.txt",
        )
        events = []
        for line in output.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        require(
            any(
                e.get("status") == "connections_verified"
                and e.get("posts") == 0
                and e.get("urgent_alerts_armed") is False
                for e in events
            ),
            "nonposting_connection_check_unverified",
        )
        if read(config).get("urgent_alerts", {}).get("enabled") is True:
            require(
                any(
                    e.get("status") == "urgent_event_source_verified"
                    and e.get("ready") is True
                    and e.get("mode") == "new_task_event"
                    and e.get("posts") == e.get("ledger_writes") == 0
                    for e in events
                ),
                "event_source_or_everyone_rights_not_verified",
            )

    def poll(self, since, revision, seconds=420):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.service("is-active")
            text = self.command(
                ["journalctl", "--user", "-u", SERVICE, "--since", since, "--no-pager", "-o", "cat"]
            )
            started = False
            for line in text.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("status") == "running" and event.get("source_revision") == revision:
                    started = True
                if started and event.get("status") == "tick" and event.get("poll") == "ok":
                    require(
                        event.get("urgent_alerts", {}).get("status") != "held", "urgent_source_held"
                    )
                    return
            time.sleep(5)
        raise Blocked("release_poll_not_observed")


class Deployment:
    def __init__(self, host):
        self.host = host
        self.base = host.home / ".local/share/dcon-projects-runtime"
        self.state = host.home / ".local/state/dcon-projects"
        self.private = host.home / ".config/dcon-projects"
        self.dropin = (
            host.home / ".config/systemd/user/dcon-projects.service.d/40-release-launcher.conf"
        )

    def snapshot(self):
        config = self.private / "config.json"
        source_revision = None
        pointers = {
            name: str(self.host.pointer(self.base / name)) for name in ("current", "source-current")
        }
        manifests = {}
        release_manifests = {}
        for pointer, target in pointers.items():
            require(Path(target).is_relative_to(self.base.resolve()), "live_release_outside_layout")
            release_root = Path(target) if pointer == "source-current" else Path(target).parent
            if (release_root / "RELEASE-MANIFEST.json").exists():
                verify(release_root)
                release_manifests[str(release_root)] = digest(
                    (release_root / "RELEASE-MANIFEST.json").read_bytes()
                )
            manifests[pointer] = digest((Path(target) / "MANIFEST.sha256.json").read_bytes())
            manifest = read(Path(target) / "MANIFEST.sha256.json")
            revision = digest(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
            if re.fullmatch(r"[0-9a-f]{64}", Path(target).name):
                require(revision == Path(target).name, "legacy_release_manifest_changed")
            if pointer == "source-current":
                source_revision = revision
            for name, expected in manifest.items():
                path = Path(target) / name
                require(
                    path.resolve().is_relative_to(Path(target))
                    and not path.is_symlink()
                    and digest(path.read_bytes()) == expected,
                    "live_source_modified",
                )
        require(read(config)["source_revision"] == source_revision, "live_source_revision_mismatch")
        return {
            "pointers": pointers,
            "config_sha256": digest(config.read_bytes()),
            "dropin_sha256": digest(self.dropin.read_bytes()) if self.dropin.exists() else None,
            "manifest_sha256": manifests,
            "release_manifest_sha256": release_manifests,
        }

    def prepare(self, release, operation, activation=None):
        manifest = verify(release)
        config = read(self.private / "config.json")
        config["source_revision"] = manifest["source_revision"]
        if activation is not None:
            require(
                activation.get("enabled") is True and activation.get("mode") == "new_task_event",
                "activation_profile_invalid",
            )
            config["urgent_alerts"] = activation
        path = operation / "config.next.json"
        atomic(path, json_bytes(config))
        self.host.verify_connection(release, path, self.private, operation)
        return path

    def deploy(self, release, activation=None):
        with self.host.deployment_lock(self.base):
            return self._deploy(release, activation)

    def _deploy(self, release, activation=None):
        manifest = verify(release)
        operation = self.base / "release-operations" / uuid.uuid4().hex
        operation.mkdir(mode=0o700, parents=True)
        before = self.snapshot()
        checkpoint = self.base / "deployed.json"
        if checkpoint.exists():
            require(read(checkpoint)["live"] == before, "unmanaged_live_change")
        candidate = self.prepare(release, operation, activation)
        atomic(
            operation / "receipt.json",
            json_bytes({"state": "prepared", "before": before, "release": str(release)}),
        )
        self.host.service("stop")
        changed = False
        try:
            with self.host.lock(self.state):
                require(self.snapshot() == before, "live_changed_during_validation")
                atomic(
                    operation / "config.before.json", (self.private / "config.json").read_bytes()
                )
                if self.dropin.exists():
                    atomic(operation / "dropin.before.conf", self.dropin.read_bytes())
                backups = operation / "databases"
                backups.mkdir(mode=0o700)
                for path in self.state.iterdir():
                    if path.suffix not in (".sqlite3", ".sqlite", ".db"):
                        continue
                    require(not path.is_symlink(), "database_symlink")
                    with (
                        closing(
                            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
                        ) as source,
                        closing(sqlite3.connect(backups / path.name)) as target,
                    ):
                        source.backup(target)
                atomic(
                    operation / "receipt.json",
                    json_bytes({"state": "backed_up", "before": before, "release": str(release)}),
                )
                changed = True
                self.host.swap(self.base / "current", release / "runtime")
                self.host.swap(self.base / "source-current", release)
                atomic(self.private / "config.json", candidate.read_bytes())
                self.dropin.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                command = (
                    "[Service]\nExecStart=\nExecStart=/usr/bin/python3 -B "
                    + str(self.base / "current/launch.py")
                    + " --private-bindings "
                    + str(self.private / "bindings.json")
                    + " --release-root "
                    + str(self.base / "source-current")
                    + " --config "
                    + str(self.private / "config.json")
                    + " --run\n"
                )
                atomic(self.dropin, command.encode())
            self.host.command(["systemctl", "--user", "daemon-reload"])
            since = datetime.now(timezone.utc).isoformat()
            self.host.service("start")
            self.host.poll(since, manifest["source_revision"])
            after = self.snapshot()
            receipt = {
                "state": "verified",
                "before": before,
                "after": after,
                "release": str(release),
                "commit": manifest["commit"],
            }
            atomic(operation / "receipt.json", json_bytes(receipt))
            atomic(
                checkpoint,
                json_bytes(
                    {"commit": manifest["commit"], "live": after, "operation": str(operation)}
                ),
            )
            return receipt, operation
        except BaseException:
            self.host.service("stop")
            if changed:
                with self.host.lock(self.state):
                    require(
                        digest((self.private / "config.json").read_bytes())
                        in (before["config_sha256"], digest(candidate.read_bytes())),
                        "concurrent_config_edit_preserved",
                    )
                    self.restore(operation, before)
            self.host.command(["systemctl", "--user", "daemon-reload"])
            self.host.service("start")
            raise

    def restore(self, operation, before):
        require(
            digest((operation / "config.before.json").read_bytes()) == before["config_sha256"],
            "backup_config_changed",
        )
        for name, target in before["pointers"].items():
            self.host.swap(self.base / name, Path(target))
        atomic(self.private / "config.json", (operation / "config.before.json").read_bytes())
        previous = operation / "dropin.before.conf"
        if previous.exists():
            atomic(self.dropin, previous.read_bytes())
        elif self.dropin.exists():
            self.dropin.unlink()

    def rollback(self, operation):
        with self.host.deployment_lock(self.base):
            return self._rollback(operation)

    def _rollback(self, operation):
        receipt = read(operation / "receipt.json")
        require(
            receipt["state"] == "verified" and self.snapshot() == receipt["after"],
            "later_release_or_config_present",
        )
        self.host.service("stop")
        try:
            with self.host.lock(self.state):
                require(self.snapshot() == receipt["after"], "live_changed_before_rollback")
                self.restore(operation, receipt["before"])
        finally:
            self.host.command(["systemctl", "--user", "daemon-reload"])
            self.host.service("start")
        receipt["state"] = "rolled_back"
        atomic(operation / "receipt.json", json_bytes(receipt))
        atomic(
            self.base / "deployed.json",
            json_bytes(
                {
                    "commit": None,
                    "live": self.snapshot(),
                    "operation": str(operation),
                    "paused": True,
                }
            ),
        )
