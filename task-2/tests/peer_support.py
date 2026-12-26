"""Load reviewed peer source read-only; all runtime state belongs to test temp dirs."""

import copy
import importlib
from pathlib import Path
import sys

PEER = Path(__file__).resolve().parents[2] / "task" / "projects-change-bot"
previous = sys.dont_write_bytecode
sys.dont_write_bytecode = True
sys.path.insert(0, str(PEER))
try:
    project_bot = importlib.import_module("project_bot")
    worker = importlib.import_module("worker")
finally:
    sys.path.remove(str(PEER))
    sys.dont_write_bytecode = previous


def snapshot(changed=False):
    item = {
        "id": "FIXTURE1",
        "title": "試作 @everyone",
        "url": project_bot.PROJECT_URL,
        "kind": "Issue",
        "state": "OPEN",
        "archived": False,
        "milestone": None,
        "assignees": ["fixture-bob"] if changed else [],
        "labels": [],
        "fields": {
            "STATUS": {
                "__typename": "ProjectV2ItemFieldSingleSelectValue",
                "field": {"id": "STATUS", "name": "Status"},
                "name": "In progress" if changed else "Todo",
                "optionId": "DOING" if changed else "TODO",
            },
            "DUE": {
                "__typename": "ProjectV2ItemFieldDateValue",
                "field": {"id": "DUE", "name": "Target date"},
                "date": "2026-11-10" if changed else "2026-11-06",
            },
        },
    }
    return {"schema_version": 1, "project_id": project_bot.PROJECT_ID, "items": {item["id"]: item}}


class FakeHTTP:
    def __init__(self):
        self.posts, self.calls = [], []
        self.failure = None
        self.response_channel = project_bot.CHANNEL_ID
        self.channel = {
            "id": project_bot.CHANNEL_ID,
            "guild_id": project_bot.GUILD_ID,
            "name": "一般",
            "type": 0,
            "permission_overwrites": [],
        }
        self.permissions = str((1 << 10) | (1 << 11))
        self.is_bot = True

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path))
        if method == "POST":
            self.posts.append(copy.deepcopy(payload))
            if self.failure:
                raise self.failure
            return {"id": str(1000 + len(self.posts)), "channel_id": self.response_channel}
        if path == f"/channels/{project_bot.CHANNEL_ID}":
            return copy.deepcopy(self.channel)
        if path == "/users/@me":
            return {"id": "FIXTURE_BOT", "bot": self.is_bot}
        if path == f"/guilds/{project_bot.GUILD_ID}":
            return {"id": project_bot.GUILD_ID, "owner_id": "FIXTURE_OWNER"}
        if path.endswith("/members/FIXTURE_BOT"):
            return {"user": {"id": "FIXTURE_BOT"}, "roles": []}
        if path.endswith("/roles"):
            return [{"id": project_bot.GUILD_ID, "permissions": self.permissions}]
        raise AssertionError(path)
