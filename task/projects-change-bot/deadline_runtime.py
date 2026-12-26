"""Composition for the approved launcher; disabled unless exact config is supplied."""

from datetime import datetime, timezone
from pathlib import Path
import deadline_reminders as reminders


def options(config):
    value = config.get("deadline_reminders", {"enabled": False})
    if value == {"enabled": False}:
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"enabled", "channel_id", "targets_verified"}
        or value["enabled"] is not True
        or value["targets_verified"] is not True
    ):
        raise ValueError("Reminder destination not verified; keep disabled")
    return reminders.Destination(value["channel_id"], config.get("bot_user_id"))


def gateway(config, transport):
    destination = options(config)
    if destination is None:
        return None
    if transport.bot_id != destination.bot_id:
        raise ValueError("Reminder bot identity changed")
    transport.bind_reminder_route(destination.channel_id)
    result = reminders.Gateway(destination, transport)
    if not result.verify():
        raise ValueError("Reminder channel identity or effective permissions failed")
    return result


def configure(
    worker,
    config,
    transport,
    state,
    source,
    worker_module,
    github_token,
    *,
    clock=lambda: datetime.now(timezone.utc),
):
    target = gateway(config, transport)
    if target is None:
        return worker
    expected = Path(source).resolve() / "task/projects-change-bot/deadline_reminders.py"
    if Path(reminders.__file__).resolve() != expected:
        raise ValueError("Unverified reminder module location")
    github = worker_module.GitHubReader(github_token)

    def metadata():
        result = github.request({"query": reminders.FIELD_QUERY})
        if result.get("errors"):
            raise ValueError("Incomplete field metadata")
        return result["data"]["organization"]["projectV2"]

    reminders.validate_fields(metadata())
    return reminders.attach(
        worker,
        Path(state) / "deadline-reminders.sqlite3",
        collector=lambda: worker_module.stable_collect(github),
        metadata=metadata,
        gateway=target,
        activated_at=clock(),
        clock=clock,
    )
