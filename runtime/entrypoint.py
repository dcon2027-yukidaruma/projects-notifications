"""Explicit DCON VM runtime. Offline inspection by default; no credential discovery."""

import argparse
import contextlib
import hashlib
import importlib
import json
import os
from pathlib import Path
import signal
import re
import stat
import sys
import threading
import urllib.request
from datetime import datetime, timezone

REVISION = "84286e1750dbba50da050bf2cf066737453b0e4da29e8e3efc0c1f0a143cb37e"
APPLICATION = "7000000000000000006"
GUILD = "7000000000000000004"
CHANNEL = "7000000000000000005"
PROJECT = "EXAMPLE_NODE_5"
PROJECTS_CHANNEL = "7000000000000000007"


class Blocked(Exception):
    pass


def emit(status, **fields):
    print(json.dumps(dict(status=status, **fields), sort_keys=True), flush=True)


def load_modules(source):
    source = Path(source).resolve(strict=True)
    manifest = json.loads((source / "MANIFEST.sha256.json").read_text(encoding="utf-8"))
    revision = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if revision != REVISION:
        raise Blocked("source_manifest_mismatch")
    for name, digest in manifest.items():
        path = source / name
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(source)
            or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        ):
            raise Blocked("source_file_mismatch")
    sys.path[:0] = [str(source / "task/projects-change-bot"), str(source / "task-2")]
    return (
        importlib.import_module("worker"),
        importlib.import_module("weekly_progress.core"),
        importlib.import_module("weekly_progress.delivery"),
    )


def validate_config(config):
    if config.get("projects_channel_id", CHANNEL) not in (CHANNEL, PROJECTS_CHANNEL):
        raise Blocked("unapproved_projects_destination")
    for key, value in [
        ("source_revision", REVISION),
        ("application_id", APPLICATION),
        ("guild_id", GUILD),
        ("channel_id", CHANNEL),
    ]:
        if config.get(key) != value:
            raise Blocked("configuration_target_mismatch")
    bot = config.get("bot_user_id")
    if bot is not None and (not isinstance(bot, str) or not bot.isdecimal()):
        raise Blocked("invalid_bot_identity")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class PinnedDiscord:
    def __init__(self, token, expected_bot, allow_post, request=None, projects_channel=CHANNEL):
        if projects_channel not in (CHANNEL, PROJECTS_CHANNEL):
            raise Blocked("unapproved_projects_destination")
        self.projects_channel = projects_channel
        self._token = token
        self._expected_bot = expected_bot
        self._allow_post = allow_post
        self._request = request or self._http
        self.bot_id = None
        self._recipient_guard = None
        self.reminder_channel = None
        self._urgent_guard = None

    def bind_reminder_route(self, channel_id):
        if (
            self.bot_id is None
            or self.reminder_channel not in (None, channel_id)
            or not isinstance(channel_id, str)
            or not re.fullmatch(r"[1-9][0-9]{16,19}", channel_id)
            or channel_id in (CHANNEL, PROJECTS_CHANNEL)
        ):
            raise Blocked("unverified_reminder_route")
        self.reminder_channel = channel_id

    def bind_urgent_guard(self, guard):
        if self.bot_id is None or self._urgent_guard is not None or not callable(guard):
            raise Blocked("urgent_guard_unverified_or_bound")
        self._urgent_guard = guard

    def send_urgent_alert(self, payload, key):
        if (
            not self._allow_post
            or self._urgent_guard is None
            or not isinstance(key, str)
            or not re.fullmatch(r"[0-9a-f]{64}", key)
            or not self._urgent_guard(key)
        ):
            raise Blocked("urgent_delivery_not_owned")
        if (
            payload.get("content") != "@everyone"
            or payload.get("allowed_mentions")
            != {"parse": ["everyone"], "users": [], "roles": [], "replied_user": False}
            or len(payload.get("embeds", [])) != 1
            or payload["embeds"][0].get("footer", {}).get("text") != "Urgent · " + key[:16]
            or payload.get("nonce") != key[:25]
            or payload.get("enforce_nonce") is not True
        ):
            raise Blocked("not_a_dedicated_creation_alert")
        return self._request("POST", "/channels/" + CHANNEL + "/messages", payload)

    def bind_recipient_guard(self, guard):
        if self.bot_id is None or self._recipient_guard is not None or not callable(guard):
            raise Blocked("recipient_guard_not_verified_or_already_bound")
        self._recipient_guard = guard

    def recipient_member(self, guild, user):
        if (
            guild != GUILD
            or not isinstance(user, str)
            or not re.fullmatch(r"[0-9]{17,20}", user)
            or self._recipient_guard is None
        ):
            raise Blocked("recipient_lookup_not_approved")
        try:
            approved = self._recipient_guard()  # fresh directory and exclusion policy on EVERY GET
        except Exception:
            raise Blocked("recipient_directory_or_exclusions_unverified") from None
        if user not in approved:
            raise Blocked("recipient_lookup_not_approved")
        member = self._request("GET", "/guilds/" + GUILD + "/members/" + user)
        if not isinstance(member, dict) or member.get("user", {}).get("id") != user:
            raise Blocked("recipient_member_identity_mismatch")
        return member

    def _http(self, method, path, payload=None):
        req = urllib.request.Request(
            "https://discord.com/api/v10" + path,
            method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Authorization": "Bot " + self._token,
                "Content-Type": "application/json",
                "User-Agent": "DCONProjectsNotifications/0.1",
            },
        )
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
                return json.load(response)
        except Exception:
            raise Blocked("discord_request_failed") from None

    def verify_identity(self):
        app = self._request("GET", "/applications/@me")
        user = self._request("GET", "/users/@me")
        if (
            app.get("id") != APPLICATION
            or user.get("bot") is not True
            or not str(user.get("id", "")).isdecimal()
        ):
            raise Blocked("discord_application_mismatch")
        self.bot_id = user["id"]
        if self._expected_bot is not None and self.bot_id != self._expected_bot:
            raise Blocked("discord_bot_mismatch")

    def __call__(self, method, path, payload=None):
        allowed = {
            "/users/@me",
            "/guilds/" + GUILD,
            "/guilds/" + GUILD + "/roles",
            "/channels/" + CHANNEL,
        }
        allowed.add("/gateway/bot")
        if self._urgent_guard is not None:
            allowed.add("/applications/@me")
        if self.reminder_channel:
            allowed.add("/applications/@me")
            allowed.add("/channels/" + self.reminder_channel)
        allowed.add("/channels/" + self.projects_channel)
        if self.bot_id:
            allowed.add("/guilds/" + GUILD + "/members/" + self.bot_id)
        if method == "POST":
            if self.reminder_channel and path == "/channels/" + self.reminder_channel + "/messages":
                mentions = (payload or {}).get("allowed_mentions", {})
                if (
                    not payload
                    or not payload.get("embeds")
                    or payload.get("content")
                    or mentions != {"parse": [], "users": [], "roles": [], "replied_user": False}
                ):
                    raise Blocked("unsafe_reminder_payload")
            mention_options = (payload or {}).get("allowed_mentions", {})
            if any(mention_options.get(k) for k in ["users", "roles", "parse"]):
                ids = mention_options.get("users", [])
                if (
                    path != "/channels/" + PROJECTS_CHANNEL + "/messages"
                    or not payload.get("embeds")
                    or mention_options.get("roles")
                    or mention_options.get("parse")
                    or not isinstance(ids, list)
                    or not ids
                    or any(not isinstance(v, str) or not v.isdecimal() for v in ids)
                    or ids != sorted(set(ids))
                    or payload.get("content") != " ".join("<@" + v + ">" for v in ids)
                ):
                    raise Blocked("mentions_require_progress_change_message")
                if self._recipient_guard is None or not set(ids).issubset(self._recipient_guard()):
                    raise Blocked("mention_recipients_not_currently_approved")
            post_targets = {
                "/channels/" + CHANNEL + "/messages",
                "/channels/" + self.projects_channel + "/messages",
            }
            if self.reminder_channel:
                post_targets.add("/channels/" + self.reminder_channel + "/messages")
            if not self._allow_post or path not in post_targets:
                raise Blocked("posting_disabled_or_wrong_target")
        elif method != "GET" or path not in allowed:
            raise Blocked("discord_api_target_rejected")
        result = self._request(method, path, payload)
        if path == "/users/@me" and (
            result.get("id") != self.bot_id or result.get("bot") is not True
        ):
            raise Blocked("discord_bot_changed")
        return result


@contextlib.contextmanager
def runtime_lock(state):
    import fcntl

    os.umask(0o077)
    if state.is_symlink():
        raise Blocked("state_directory_symlink")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in [
        "run.lock",
        "projects.sqlite3",
        "weekly.sqlite3",
        "mentions.sqlite3",
        "deadline-reminders.sqlite3",
        "urgent-alerts.sqlite3",
    ]:
        if (state / name).is_symlink():
            raise Blocked("state_file_symlink")
    with (state / "run.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Blocked("already_running") from None
        yield


def configure_weekly(worker, config, source):
    # Called only after the whole immutable source manifest has been checked.
    # The existing shared loop remains the only scheduler and transport owner.
    startup = importlib.import_module("weekly_progress.startup")
    values = config.get("weekly")
    if values is None:
        values = json.loads(
            (Path(source) / "task-2/deploy/weekly.disabled.json").read_text(encoding="utf-8")
        )
    weekly = startup.WeeklyConfig.from_mapping(values)
    # Optional mention composition wraps the same Worker, not another scheduler.
    startup.attach_weekly_guard(getattr(worker, "worker", worker), weekly)


def private_json(path):
    if (
        not hasattr(os, "getuid")
        or path.is_symlink()
        or path.resolve(strict=True) != path.absolute()
        or path.parent.stat().st_uid != os.getuid()
        or stat.S_IMODE(path.parent.stat().st_mode) != 0o700
    ):
        raise Blocked("private_mapping_or_policy_invalid")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as stream:
        metadata = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > 65536
        ):
            raise Blocked("private_mapping_or_policy_invalid")
        raw = stream.read(65537)
        if len(raw) > 65536:
            raise Blocked("private_mapping_or_policy_too_large")
        return json.loads(raw)


def normalize_empty_full_body(value):
    """A full-media null body is empty only when every representation is empty.

    Missing/nonempty/invalid rendered fields remain untouched for the strict parser.
    No raw text is searched or rendered and no mention identity is inferred.
    """
    if isinstance(value, list):
        return [normalize_empty_full_body(record) for record in value]
    if (
        isinstance(value, dict)
        and {"body", "body_html", "body_text"} <= value.keys()
        and value["body"] is None
        and value["body_html"] is None
        and value["body_text"] in (None, "")
    ):
        return dict(value, body_html="")
    return value


def configure_mentions(
    worker,
    config,
    source,
    github_token,
    transport,
    state,
    *,
    directory_provider=None,
    exclusion_provider=None,
    github_request=None,
    clock=lambda: datetime.now(timezone.utc),
):
    options = config.get("mentions", {"enabled": False})
    if (
        not isinstance(options, dict)
        or set(options) not in ({"enabled"}, {"enabled", "assignment_mode"})
        or type(options["enabled"]) is not bool
        or options.get("assignment_mode", "companion") not in ("companion", "inline")
    ):
        raise Blocked("invalid_mention_configuration")
    if not options["enabled"]:
        return worker
    modules = []
    for name in ["mention_adapter", "mention_runtime", "mention_exclusions", "directory_provider"]:
        module = importlib.import_module(name)
        expected = Path(source).resolve(strict=True) / "task/projects-change-bot" / (name + ".py")
        if Path(module.__file__).resolve(strict=True) != expected:
            raise Blocked("mention_module_not_from_pinned_source")
        modules.append(module)
    adapter, integration, exclusions, provider = modules
    private = Path.home() / ".config/dcon-projects"
    if directory_provider is None:

        def directory_provider():
            value = private_json(private / "mention-directory.json")
            if set(value) != {"source_id", "sheet", "loaded_at", "rows"}:
                raise Blocked("mapping_snapshot_invalid")
            return adapter.Directory(
                value["rows"],
                loaded_at=datetime.fromisoformat(value["loaded_at"]),
                source_id=value["source_id"],
                sheet=value["sheet"],
            )

    if exclusion_provider is None:

        def exclusion_provider():
            value = private_json(private / "mention-exclusions.json")
            if (
                set(value) != {"version", "github_logins", "discord_user_ids"}
                or value["version"] != 1
            ):
                raise Blocked("exclusion_policy_invalid")
            return exclusions.ExclusionPolicy(value["github_logins"], value["discord_user_ids"])

    def approved_recipients():
        directory, policy = directory_provider(), exclusion_provider()
        return provider.verified_recipient_ids(directory, policy, clock())

    transport.bind_recipient_guard(approved_recipients)
    source_pattern = r"/repos/example-org/example-repo/issues/[1-9][0-9]*(?:/comments\?per_page=100&page=[1-9][0-9]*)?"

    def approved_github_get(path):
        if not (re.fullmatch(source_pattern, path) or re.fullmatch(r"/users/[a-zA-Z0-9-]+", path)):
            raise Blocked("mention_source_outside_approved_repository")
        request = urllib.request.Request(
            "https://api.github.com" + path,
            headers={
                "Authorization": "Bearer " + github_token,
                "Accept": "application/vnd.github.full+json",
                "User-Agent": "DCONProjectsNotifications/0.1",
            },
        )
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("bounded response")
            return normalize_empty_full_body(json.loads(raw))
        except Exception:
            raise Blocked("approved_github_source_read_failed") from None

    github = adapter.GitHubRestReader(github_token, request=github_request or approved_github_get)

    def source_get(path):
        if not re.fullmatch(source_pattern, path):
            raise Blocked("mention_source_outside_approved_repository")
        return github(path)

    runtime = integration.attach_mentions(
        worker,
        state / "mentions.sqlite3",
        source_get=source_get,
        directory_loader=directory_provider,
        github_user=lambda login: github("/users/" + login),
        guild_member=transport.recipient_member,
        exclusion_loader=exclusion_provider,
    )
    from unified_mentions import UnifiedRuntime
    from inline_assignments import InlineAssignmentsGateway, event_after_boundary

    runtime = UnifiedRuntime(runtime)
    original_gateway = worker.change_gateway
    worker.change_gateway = InlineAssignmentsGateway(
        original_gateway,
        directory=directory_provider,
        policy=exclusion_provider,
        github_user=lambda login: github("/users/" + login),
        guild_member=transport.recipient_member,
        boundary=lambda event: (
            event_after_boundary(runtime, event, clock())
            and runtime.event_after_boundary(event, clock())
        ),
        clock=clock,
    )
    return runtime


def configure_sheet_sync(config, source):
    options = config.get("sheet_sync", {"enabled": False})
    if options == {"enabled": False}:
        return None
    if (
        not isinstance(options, dict)
        or set(options) != {"enabled", "key_id"}
        or options["enabled"] is not True
    ):
        raise Blocked("invalid_sheet_sync_configuration")
    import sheet_sync

    provider = importlib.import_module("directory_provider")
    expected = Path(source).resolve(strict=True) / "task/projects-change-bot/directory_provider.py"
    if Path(provider.__file__).resolve(strict=True) != expected:
        raise Blocked("sheet_provider_not_from_pinned_source")
    private = Path.home() / ".config/dcon-projects"
    key_directory = private / "sheet-reader-rsa2048"

    def sign(data):
        key = sheet_sync.validate_key(key_directory)
        return sheet_sync.openssl(["dgst", "-sha256", "-sign", str(key)], data)

    reader = sheet_sync.SheetReader(
        options["key_id"], key_directory / "private-key.pem", signer=sign
    )
    return sheet_sync.Synchronizer(reader, provider, private / "mention-directory.json")


def configure_presence(config, transport, token):
    options = config.get("presence", {"enabled": False})
    if options == {"enabled": False}:
        return None
    if options != {"enabled": True}:
        raise Blocked("invalid_presence_configuration")
    from presence import GatewayPresence

    return GatewayPresence(
        token,
        transport.bot_id,
        APPLICATION,
        lambda: transport("GET", "/gateway/bot"),
        report=lambda **fields: emit("gateway", **fields),
    )


def configure_urgent(
    worker, config, transport, state, source, worker_module, github_token, **kwargs
):
    integration = importlib.import_module("urgent_runtime")
    project = importlib.import_module("project_bot")
    return integration.configure(
        worker,
        config,
        transport,
        state,
        source,
        worker_module,
        github_token,
        project_id=PROJECT,
        project_url=project.PROJECT_URL,
        **kwargs,
    )


def main(
    argv=None,
    *,
    env=None,
    loader=load_modules,
    lock=runtime_lock,
    discord_request=None,
    stop=None,
    install_signals=True,
    weekly_setup=configure_weekly,
    mention_setup=configure_mentions,
    directory_provider=None,
    presence_setup=configure_presence,
    sync_setup=configure_sheet_sync,
    urgent_setup=configure_urgent,
):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "--source-root",
        default=str(Path.home() / ".local/share/dcon-projects-runtime/source-current"),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--verify-connection", action="store_true")
    mode.add_argument("--run", action="store_true")
    args = parser.parse_args(argv)
    worker = None
    presence = None
    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
        validate_config(config)
        modules = loader(args.source_root)
        if not args.run and not args.verify_connection:
            emit(
                "offline_check_passed",
                source_revision=REVISION,
                enabled=config.get("enabled") is True,
                targets_verified=config.get("targets_verified") is True,
                bot_identity_configured=config.get("bot_user_id") is not None,
                live_connections=0,
                posts=0,
                urgent_alerts_armed=False,
            )
            return 0
        if args.run and (
            config.get("enabled") is not True
            or config.get("targets_verified") is not True
            or not config.get("bot_user_id")
        ):
            raise Blocked("activation_or_identity_not_verified")
        values = os.environ if env is None else env
        github_token = values.get("GITHUB_READ_TOKEN")
        discord_token = values.get("DISCORD_BOT_TOKEN")
        if not github_token or not discord_token:
            raise Blocked("dedicated_credentials_missing")
        transport = PinnedDiscord(
            discord_token,
            config.get("bot_user_id"),
            args.run,
            discord_request,
            config.get("projects_channel_id", CHANNEL),
        )
        transport.verify_identity()
        worker_module, core, delivery = modules
        gateway = worker_module.SharedDiscordGateway(discord_token, transport)
        if not gateway.verify_target(GUILD, CHANNEL):
            raise Blocked("discord_target_or_permissions_unverified")
        if args.verify_connection:
            from deadline_runtime import gateway as reminder_gateway

            reminder_target = reminder_gateway(config, transport)
            if reminder_target is not None:
                emit(
                    "reminder_destination_verified",
                    channel_id=reminder_target.destination.channel_id,
                    posts=0,
                )
            snapshot = worker_module.stable_collect(worker_module.GitHubReader(github_token))
            if snapshot.get("project_id") != PROJECT:
                raise Blocked("github_project_mismatch")
            if config.get("urgent_alerts", {}).get("enabled") is True:
                import urgent_events

                try:
                    verified = urgent_events.verify_configuration(
                        config,
                        transport,
                        args.source_root,
                        worker_module,
                        github_token,
                        project_id=PROJECT,
                        project_url=importlib.import_module("project_bot").PROJECT_URL,
                    )
                except ValueError as error:
                    raise Blocked(str(error)) from None
                emit("urgent_event_source_verified", **verified)
            emit(
                "connections_verified",
                application_id=APPLICATION,
                bot_user_id=transport.bot_id,
                guild_id=GUILD,
                channel_id=CHANNEL,
                project_id=PROJECT,
                items=len(snapshot["items"]),
                posts=0,
                urgent_alerts_armed=False,
            )
            return 0
        state = Path.home() / ".local/state/dcon-projects"
        with lock(state):
            settings = worker_module.Settings.from_mapping(
                {
                    "GITHUB_READ_TOKEN": github_token,
                    "DISCORD_BOT_TOKEN": discord_token,
                    "PROJECTS_DB": str(state / "projects.sqlite3"),
                    "WEEKLY_LEDGER_DB": str(state / "weekly.sqlite3"),
                }
            )
            worker = worker_module.build_worker(
                settings,
                weekly_render=core.render,
                weekly_ledger_type=delivery.Ledger,
                discord_request=transport,
            )
            if config.get("projects_channel_id", CHANNEL) != CHANNEL:
                from projects_route import configure

                configure(worker, config, worker_module, discord_token, transport)
            weekly_setup(worker, config, args.source_root)
            sheet_sync_worker = sync_setup(config, args.source_root)
            if sheet_sync_worker is not None:
                emit("sheet_sync", result=sheet_sync_worker.tick())
            worker = mention_setup(
                worker,
                config,
                args.source_root,
                github_token,
                transport,
                state,
                directory_provider=directory_provider,
            )
            if config.get("mentions", {}).get("enabled") is True:
                from sheet_sync import ActivationGuard

                worker = ActivationGuard(worker)
                emit(
                    "mention_baselines", result=worker.prepare_baselines(datetime.now(timezone.utc))
                )
            if sheet_sync_worker is not None:
                from sheet_sync import SyncedWorker

                worker = SyncedWorker(worker, sheet_sync_worker)
            from deadline_runtime import configure as configure_deadlines

            worker = configure_deadlines(
                worker, config, transport, state, args.source_root, worker_module, github_token
            )
            worker = urgent_setup(
                worker, config, transport, state, args.source_root, worker_module, github_token
            )
            event = stop if stop is not None else threading.Event()
            if install_signals:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(sig, lambda *_: event.set())
            presence = presence_setup(config, transport, discord_token)
            if presence is not None:
                presence.start(event)
            emit("running", source_revision=REVISION)
            worker_module.run(
                worker, event, interval=30, report=lambda result: emit("tick", **result)
            )
            return 0
    except Blocked as error:
        emit("blocked", reason=str(error))
        return 2
    except Exception:
        emit("failed", reason="details_suppressed")
        return 1
    finally:
        if presence is not None:
            try:
                presence.close()
            except Exception:
                emit("gateway_cleanup_failed")
        if worker is not None:
            try:
                worker.close()
            except Exception:
                emit("cleanup_failed", reason="details_suppressed")


if __name__ == "__main__":
    raise SystemExit(main())
