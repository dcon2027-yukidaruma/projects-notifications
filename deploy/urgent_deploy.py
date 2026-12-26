"""Root-only staged rollout of a verified disabled candidate; no credential discovery.

Run deploy/rollback only on the existing VM. Tests use an injected fake backend.
Operational output never includes subprocess output, config or database contents.
"""

import argparse
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
import zipfile

SERVICE = "dcon-projects.service"


class Held(Exception):
    pass


def require(value, reason):
    if not value:
        raise Held(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def private_write(path, data):
    path = Path(path)
    require(not path.is_symlink(), "symlink_private_file")
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def verify_release(root, revision):
    root = Path(root)
    require(root.is_dir() and not root.is_symlink(), "release_not_immutable_directory")
    manifest = read_json(root / "MANIFEST.sha256.json")
    require(sha(canonical(manifest)) == revision, "manifest_revision_mismatch")
    for name, digest in manifest.items():
        relative = PurePosixPath(name)
        require(
            not relative.is_absolute() and ".." not in relative.parts and "\\" not in name,
            "manifest_path_invalid",
        )
        path = root / name
        require(
            path.resolve().is_relative_to(root.resolve())
            and path.is_file()
            and not path.is_symlink(),
            "manifest_file_invalid",
        )
        require(sha(path.read_bytes()) == digest, "manifest_file_mismatch")
    return manifest


def extract(archive, destination, expected):
    require(re.fullmatch("[0-9a-f]{64}", expected or "") is not None, "archive_hash_required")
    require(sha(Path(archive).read_bytes()) == expected, "archive_hash_mismatch")
    destination = Path(destination)
    require(not destination.exists(), "stage_already_exists")
    with zipfile.ZipFile(archive) as z:
        names = set()
        total = 0
        for item in z.infolist():
            name = PurePosixPath(item.filename)
            require(
                not name.is_absolute()
                and ".." not in name.parts
                and "\\" not in item.filename
                and ":" not in item.filename
                and item.filename not in names,
                "archive_path_invalid",
            )
            require(not stat.S_ISLNK(item.external_attr >> 16), "archive_symlink")
            names.add(item.filename)
            total += item.file_size
        require(total < 100 * 1024 * 1024 and len(names) < 2000, "archive_size_limit")
        destination.mkdir(mode=0o700, parents=True)
        for item in z.infolist():
            path = destination / item.filename
            if item.is_dir():
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            else:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                private_write(path, z.read(item))
    plan = read_json(destination / "plan.json")
    require(plan.get("urgent_enabled") is False, "candidate_default_must_be_disabled")
    verify_release(
        destination / "source-releases" / plan["source_revision"], plan["source_revision"]
    )
    verify_release(destination / "releases" / plan["runtime_revision"], plan["runtime_revision"])
    return plan


def merge_config(current, revision, activation=None):
    require(
        current.get("urgent_alerts", {"enabled": False}) == {"enabled": False},
        "existing_urgent_activation_requires_review",
    )
    if activation is not None:
        require(
            set(activation)
            == {"enabled", "mode", "priority_field_id", "urgent_option_id", "issue_field_id"}
            and activation["enabled"] is True
            and activation["mode"] == "new_task_event"
            and all(
                isinstance(activation[k], str) and activation[k]
                for k in ("priority_field_id", "urgent_option_id", "issue_field_id")
            ),
            "invalid_event_activation_profile",
        )
    result = dict(current, source_revision=revision, urgent_alerts=activation or {"enabled": False})
    return result


def replace_link(path, target):
    path = Path(path)
    require(path.is_symlink(), "live_pointer_not_symlink")
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        temporary.symlink_to(target, target_is_directory=True)
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary.is_symlink():
            temporary.unlink()


class Host:
    def __init__(self, user):
        import pwd

        require(os.geteuid() == 0, "root_required")
        self.account = pwd.getpwnam(user)
        self.home = Path(self.account.pw_dir)
        self.uid, self.gid = self.account.pw_uid, self.account.pw_gid
        require(self.uid != 0 and self.home.is_absolute(), "nonroot_service_owner_required")
        self.prefix = [
            "runuser",
            "-u",
            user,
            "--",
            "env",
            "XDG_RUNTIME_DIR=/run/user/" + str(self.uid),
            "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/" + str(self.uid) + "/bus",
        ]
        require(
            Path("/run/user/" + str(self.uid) + "/bus").exists(), "existing_user_bus_unavailable"
        )

    def command(self, args, *, env=None, cwd=None, timeout=180, record=None):
        clean = {
            k: v
            for k, v in os.environ.items()
            if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_READ_TOKEN", "DISCORD_BOT_TOKEN")
        }
        command = (
            self.prefix
            + (["env"] + [k + "=" + v for k, v in env.items()] if env else [])
            + list(args)
        )
        result = subprocess.run(command, cwd=cwd, env=clean, capture_output=True, timeout=timeout)
        if record is not None:
            private_write(record, result.stdout + result.stderr)
            self.own(record)
        require(result.returncode == 0, "subprocess_failed_" + Path(args[0]).name)
        return result.stdout.decode("utf-8", errors="replace")

    def ctl(self, *args):
        return self.command(["systemctl", "--user", *args])

    def verify_service(self, base, private):
        command = self.ctl("show", "-p", "ExecStart", "--value", SERVICE)
        files = self.ctl("show", "-p", "EnvironmentFiles", "--value", SERVICE)
        require(
            str(base / "current/entrypoint.py") in command
            and "--run" in command
            and str(private / "config.json") in command,
            "existing_service_launcher_layout_mismatch",
        )
        require(
            str(private / "runtime.env") in files, "existing_service_environment_layout_mismatch"
        )

    def pointer(self, path):
        require(Path(path).is_symlink(), "live_pointer_not_symlink")
        return Path(path).resolve(strict=True)

    def swap(self, path, target):
        replace_link(path, target)

    def own(self, path):
        path = Path(path)
        for entry in [path, *path.rglob("*")] if path.is_dir() else [path]:
            require(not entry.is_symlink(), "unexpected_staging_symlink")
            os.chown(entry, self.uid, self.gid)
            os.chmod(entry, 0o700 if entry.is_dir() else 0o600)

    def check_private(self, path, directory=False):
        info = Path(path).lstat()
        require(
            not stat.S_ISLNK(info.st_mode) and info.st_uid == self.uid and not info.st_mode & 0o077,
            "private_path_owner_or_mode",
        )
        require(
            stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
            "private_path_type",
        )

    @contextmanager
    def lock(self, state):
        import fcntl

        self.check_private(state, True)
        path = state / "run.lock"
        self.check_private(path)
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def verify_connection(self, runtime, source, config, envfile):
        output = self.command(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--wait",
                "--pipe",
                "--collect",
                "--unit=projects-candidate-verify-" + uuid.uuid4().hex[:12],
                "--property=UMask=0077",
                "--property=EnvironmentFile=" + str(envfile),
                "/usr/bin/python3",
                "-B",
                str(runtime / "entrypoint.py"),
                "--config",
                str(config),
                "--source-root",
                str(source),
                "--verify-connection",
            ],
            record=Path(config).parent / "verify-connection.txt",
        )
        events = []
        for line in output.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
        require(
            any(
                e.get("status") == "connections_verified"
                and e.get("posts") == 0
                and e.get("urgent_alerts_armed") is False
                for e in events
            ),
            "nonposting_connection_check_unverified",
        )
        if read_json(config).get("urgent_alerts", {}).get("enabled") is True:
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

    def wait_poll(self, since, revision, seconds, urgent_required=True, enabled=False):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.ctl("is-active", "--quiet", SERVICE)
            output = self.command(
                ["journalctl", "--user", "-u", SERVICE, "--since", since, "--no-pager", "-o", "cat"]
            )
            started = False
            for line in output.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("status") == "running" and event.get("source_revision") == revision:
                    started = True
                urgent = event.get("urgent_alerts", {})
                acceptable = (
                    (urgent.get("status") == "ok" and urgent.get("mode") == "new_task_event")
                    if enabled
                    else urgent.get("status") == "disabled"
                )
                if (
                    started
                    and event.get("status") == "tick"
                    and event.get("poll") == "ok"
                    and (not urgent_required or acceptable)
                ):
                    return
            time.sleep(5)
        raise Held("new_revision_successful_poll_not_observed")


class Rollout:
    def __init__(self, host):
        self.host = host
        self.activation = None
        self.base = host.home / ".local/share/dcon-projects-runtime"
        self.private = host.home / ".config/dcon-projects"
        self.state = host.home / ".local/state/dcon-projects"

    def live(self, plan):
        h = self.host
        require(
            not self.base.is_symlink() and self.base.resolve() == self.base,
            "runtime_layout_symlink",
        )
        h.verify_service(self.base, self.private)
        h.check_private(self.private, True)
        h.check_private(self.private / "config.json")
        h.check_private(self.private / "runtime.env")
        paths = {}
        for link, group, key in [
            ("current", "releases", "base_runtime"),
            ("source-current", "source-releases", "base_source"),
        ]:
            pointer = self.base / link
            path = h.pointer(pointer)
            require(
                path.parent == self.base / group and path.name == plan[key], "live_base_changed"
            )
            verify_release(path, plan[key])
            paths[link] = str(path)
        config = read_json(self.private / "config.json")
        require(
            config.get("source_revision") == plan["base_source"], "live_config_revision_mismatch"
        )
        merge_config(config, plan["source_revision"], self.activation)
        h.ctl("is-active", "--quiet", SERVICE)
        return paths, config

    def install(self, stage, plan):
        for group, key in [
            ("source-releases", "source_revision"),
            ("releases", "runtime_revision"),
        ]:
            source = stage / group / plan[key]
            target = self.base / group / plan[key]
            if target.exists():
                verify_release(target, plan[key])
                continue
            temporary = target.with_name("." + target.name + "." + uuid.uuid4().hex)
            shutil.copytree(source, temporary)
            self.host.own(temporary)
            verify_release(temporary, plan[key])
            os.rename(temporary, target)
        return self.base / "source-releases" / plan[
            "source_revision"
        ], self.base / "releases" / plan["runtime_revision"]

    def tests(self, stage, source, runtime, operation):
        env = {
            "PYTHONDONTWRITEBYTECODE": "1",
            "DCON_TEST_SOURCE_ROOT": str(source),
            "DCON_DEADLINE_CANDIDATE_ROOT": str(stage),
            "PYTHONPATH": str(source / "task/projects-change-bot") + ":" + str(source / "task-2"),
        }
        for name, cwd, args in [
            (
                "source",
                source / "task/projects-change-bot",
                ["-m", "unittest", "discover", "-s", ".", "-q"],
            ),
            ("runtime", runtime, ["-m", "unittest", "discover", "-s", ".", "-q"]),
            ("weekly", source / "task-2", ["-m", "unittest", "discover", "-s", "tests", "-q"]),
            (
                "deployment",
                stage / "deploy",
                ["-m", "unittest", "discover", "-s", ".", "-p", "test_urgent_deploy.py", "-q"],
            ),
            (
                "offline",
                runtime,
                [
                    str(runtime / "entrypoint.py"),
                    "--config",
                    str(runtime / "config.example.json"),
                    "--source-root",
                    str(source),
                    "--check",
                ],
            ),
        ]:
            # unittest writes its report to stderr; retain it privately through the backend.
            print(json.dumps({"stage": name, "status": "running"}), flush=True)
            self.host.command(
                ["/usr/bin/python3", "-B", *args],
                cwd=cwd,
                env=env,
                record=operation / ("test-" + name + ".txt"),
            )
            print(json.dumps({"stage": name, "status": "passed"}), flush=True)

    def save(self, operation, receipt):
        private_write(operation / "receipt.json", json.dumps(receipt, indent=2).encode())
        self.host.own(operation)

    def deploy(self, stage, plan, operation, wait_seconds=420):
        h = self.host
        old, config = self.live(plan)
        source, runtime = self.install(stage, plan)
        self.tests(stage, source, runtime, operation)
        candidate = operation / "candidate-config.json"
        private_write(
            candidate,
            json.dumps(
                merge_config(config, plan["source_revision"], self.activation), indent=2
            ).encode(),
        )
        h.own(candidate)
        h.verify_connection(runtime, source, candidate, self.private / "runtime.env")
        receipt = {
            "old_links": old,
            "new_source": str(source),
            "new_runtime": str(runtime),
            "old_config_sha256": sha((self.private / "config.json").read_bytes()),
            "new_config_sha256": sha(candidate.read_bytes()),
            "status": "prepared",
        }
        self.save(operation, receipt)
        h.ctl("stop", SERVICE)
        switched = False
        try:
            with h.lock(self.state):
                # No writer after stop: verify bases again without is-active.
                for name, target in old.items():
                    require(
                        str(h.pointer(self.base / name)) == target, "live_base_changed_after_stop"
                    )
                require(
                    sha((self.private / "config.json").read_bytes())
                    == receipt["old_config_sha256"],
                    "config_changed_after_validation",
                )
                for key, group in [
                    ("base_source", "source-releases"),
                    ("base_runtime", "releases"),
                ]:
                    verify_release(self.base / group / plan[key], plan[key])
                verify_release(source, plan["source_revision"])
                verify_release(runtime, plan["runtime_revision"])
                private_write(
                    operation / "config.before.json", (self.private / "config.json").read_bytes()
                )
                backups = operation / "sqlite-backups"
                backups.mkdir(mode=0o700)
                for db in self.state.iterdir():
                    if db.suffix not in (".sqlite3", ".sqlite", ".db"):
                        continue
                    h.check_private(db)
                    with (
                        closing(
                            sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
                        ) as original,
                        closing(sqlite3.connect(backups / db.name)) as copy,
                    ):
                        original.backup(copy)
                receipt["status"] = "backed_up"
                self.save(operation, receipt)
                # Mark before first replace so partial switch is also recoverable.
                switched = True
                h.swap(self.base / "source-current", source)
                h.swap(self.base / "current", runtime)
                private_write(self.private / "config.json", candidate.read_bytes())
                h.own(self.private / "config.json")
                receipt["status"] = "switched"
                self.save(operation, receipt)
            since = datetime.now(timezone.utc).isoformat()
            h.ctl("start", SERVICE)
            h.wait_poll(
                since, plan["source_revision"], wait_seconds, enabled=self.activation is not None
            )
            receipt["status"] = "verified"
            self.save(operation, receipt)
        except BaseException:
            # Never restore database snapshots: new delivery receipts must survive.
            h.ctl("stop", SERVICE)
            if switched:
                with h.lock(self.state):
                    require(
                        sha((self.private / "config.json").read_bytes())
                        in (receipt["old_config_sha256"], receipt["new_config_sha256"]),
                        "concurrent_config_edit_preserved",
                    )
                    self.restore(operation, receipt)
            h.ctl("start", SERVICE)
            receipt["status"] = "rolled_back_after_failure"
            self.save(operation, receipt)
            raise
        return receipt

    def restore(self, operation, receipt):
        before = operation / "config.before.json"
        require(
            sha(before.read_bytes()) == receipt["old_config_sha256"], "backup_config_hash_mismatch"
        )
        for name, target in receipt["old_links"].items():
            target = Path(target)
            require(
                target.parent in (self.base / "releases", self.base / "source-releases"),
                "rollback_target_outside_layout",
            )
            verify_release(target, target.name)
        for name, target in receipt["old_links"].items():
            self.host.swap(self.base / name, Path(target))
        private_write(self.private / "config.json", before.read_bytes())
        self.host.own(self.private / "config.json")

    def rollback(self, operation):
        receipt = read_json(operation / "receipt.json")
        require(
            receipt["status"] in ("prepared", "backed_up", "verified", "switched"),
            "receipt_not_rollbackable",
        )

        def validate():
            for name, new in [
                ("current", receipt["new_runtime"]),
                ("source-current", receipt["new_source"]),
            ]:
                allowed = (
                    [receipt["old_links"][name]]
                    if receipt["status"] == "prepared"
                    else [receipt["old_links"][name], new]
                )
                if receipt["status"] == "verified":
                    allowed = [new]
                require(
                    str(self.host.pointer(self.base / name)) in allowed, "newer_release_present"
                )
            allowed_hashes = (
                [receipt["old_config_sha256"]]
                if receipt["status"] == "prepared"
                else [receipt["old_config_sha256"], receipt["new_config_sha256"]]
            )
            if receipt["status"] == "verified":
                allowed_hashes = [receipt["new_config_sha256"]]
            require(
                sha((self.private / "config.json").read_bytes()) in allowed_hashes,
                "newer_config_present",
            )

        validate()
        since = datetime.now(timezone.utc).isoformat()
        self.host.ctl("stop", SERVICE)
        try:
            with self.host.lock(self.state):
                validate()
                if receipt["status"] != "prepared":
                    self.restore(operation, receipt)
        finally:
            self.host.ctl("start", SERVICE)
        self.host.ctl("is-active", "--quiet", SERVICE)
        self.host.wait_poll(
            since, Path(receipt["old_links"]["source-current"]).name, 420, urgent_required=False
        )
        receipt["status"] = "rolled_back"
        self.save(operation, receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["stage", "deploy", "rollback"])
    parser.add_argument(
        "--user",
        help="Existing service owner; auto-detected only when exactly one matching layout exists",
    )
    parser.add_argument("--archive")
    parser.add_argument("--sha256")
    parser.add_argument(
        "--operation", help="Existing private operation directory for rollback only"
    )
    parser.add_argument("--wait-seconds", type=int, default=420)
    parser.add_argument(
        "--enable-urgent",
        action="store_true",
        help="Use the pinned event-mode profile after readonly native-field/everyone checks",
    )
    args = parser.parse_args(argv)
    operation = None
    try:
        os.umask(0o077)
        if args.user is None:
            import pwd

            require(os.geteuid() == 0, "root_required")
            owners = [
                p.pw_name
                for p in pwd.getpwall()
                if p.pw_uid != 0
                and (Path(p.pw_dir) / ".local/share/dcon-projects-runtime/current").is_symlink()
                and (
                    Path(p.pw_dir) / ".local/share/dcon-projects-runtime/source-current"
                ).is_symlink()
                and (Path(p.pw_dir) / ".config/dcon-projects/config.json").is_file()
            ]
            require(len(owners) == 1, "service_owner_ambiguous_use_user_argument")
            args.user = owners[0]
        require(30 <= args.wait_seconds <= 900, "poll_timeout_out_of_range")
        host = Host(args.user)
        rollout = Rollout(host)
        if args.action == "rollback":
            operation = Path(args.operation or "").resolve()
            require(
                operation.parent == rollout.base / "operations", "operation_outside_private_layout"
            )
            host.check_private(operation, True)
            rollout.rollback(operation)
        else:
            require(args.archive and args.sha256, "archive_and_hash_required")
            operations = rollout.base / "operations"
            require(not operations.is_symlink(), "operations_symlink")
            operations.mkdir(mode=0o700, exist_ok=True)
            operation = operations / (
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
            )
            operation.mkdir(mode=0o700)
            plan = extract(args.archive, operation / "stage", args.sha256)
            host.own(operation)
            if args.enable_urgent:
                require(
                    plan.get("creation_producer_available") is True
                    and plan.get("urgent_mode") == "new_task_event",
                    "event_mode_not_available",
                )
                rollout.activation = read_json(operation / "stage/urgent-activation.json")
            rollout.live(plan)
            if args.action == "deploy":
                rollout.deploy(operation / "stage", plan, operation, args.wait_seconds)
        print(
            json.dumps(
                {
                    "status": args.action + "_complete",
                    "operation": str(operation),
                    "urgent_enabled": rollout.activation is not None and args.action == "deploy",
                }
            )
        )
        return 0
    except Exception as error:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "service": SERVICE,
                    "operation": str(operation) if operation else None,
                    "reason": str(error) if isinstance(error, Held) else type(error).__name__,
                }
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
