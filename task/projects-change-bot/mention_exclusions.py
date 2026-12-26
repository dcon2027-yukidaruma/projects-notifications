"""Notification-only exclusions, kept separate from the synchronized directory."""

import hashlib
import json
from pathlib import Path
import re


class ExclusionPolicy:
    def __init__(self, github_logins=(), discord_user_ids=()):
        if not all(
            isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", v)
            for v in github_logins
        ):
            raise ValueError("Invalid excluded GitHub login")
        if not all(
            isinstance(v, str) and re.fullmatch(r"[0-9]{17,20}", v) and 0 < int(v) < 2**64
            for v in discord_user_ids
        ):
            raise ValueError("Invalid excluded Discord user ID")
        self.github_logins = frozenset(v.casefold() for v in github_logins)
        self.discord_user_ids = frozenset(discord_user_ids)
        self.fingerprint = hashlib.sha256(
            json.dumps([sorted(self.github_logins), sorted(self.discord_user_ids)]).encode()
        ).hexdigest()

    @classmethod
    def load(cls):
        path = Path.home() / ".config/dcon-projects/mention-exclusions.json"
        if path.is_symlink():
            raise ValueError("Exclusion policy must not be a symlink")
        data = json.loads(path.read_text(encoding="utf-8"))
        if set(data) != {"version", "github_logins", "discord_user_ids"} or data["version"] != 1:
            raise ValueError("Unrecognized exclusion policy")
        if not isinstance(data["github_logins"], list) or not isinstance(
            data["discord_user_ids"], list
        ):
            raise ValueError("Invalid exclusion lists")
        return cls(data["github_logins"], data["discord_user_ids"])

    def logins(self, values):
        return [v for v in values if v.casefold() not in self.github_logins]

    def recipients(self, values):
        return {
            k: v
            for k, v in values.items()
            if k.casefold() not in self.github_logins and v not in self.discord_user_ids
        }
