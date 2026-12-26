"""Validated assignee pings in the ordinary change message, never in an embed."""

import hashlib
import json
from datetime import datetime, timezone


class InlineAssignmentsGateway:
    def __init__(
        self,
        gateway,
        *,
        directory,
        policy,
        github_user,
        guild_member,
        boundary,
        clock=lambda: datetime.now(timezone.utc),
    ):
        self.gateway = gateway
        self.channel_id = gateway.channel_id
        self.directory = directory
        self.policy = policy
        self.github_user = github_user
        self.guild_member = guild_member
        self.boundary = boundary
        self.clock = clock
        self._permit = None

    def verify_target(self, guild, channel):
        return self.gateway.verify_target(guild, channel)

    @staticmethod
    def digest(payload):
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def recipients(self, event):
        from mention_adapter import normalize_login

        if not self.boundary(event):
            return {}, None, None
        before = event.get("before") or {}
        after = event.get("after") or {}
        previous = {normalize_login(v) for v in before.get("assignees", [])}
        current = {normalize_login(v) for v in after.get("assignees", [])}
        added = previous.symmetric_difference(current)
        for source in event.get("source_changes", []):
            added.update(normalize_login(v) for v in source.get("added_mentions", []))
        policy = self.policy()
        added = policy.logins(sorted(added))
        if not added:
            return {}, None, None
        directory = self.directory()
        now = self.clock()
        recipients = policy.recipients(directory.resolve(added, now))
        if len(recipients) > 50:
            raise ValueError("recipient_limit")
        for login, ident in recipients.items():
            user = self.github_user(login)
            member = self.guild_member("7000000000000000004", ident)
            if (
                normalize_login(user.get("login")) != login
                or type(user.get("id")) is not int
                or user["id"] <= 0
                or member.get("user", {}).get("id") != ident
            ):
                raise ValueError("recipient_identity_unverified")
        return recipients, directory.fingerprint, policy.fingerprint

    def prepare_change(self, event, payload):
        # No external POST here. A failed ping check does not stop the ordinary notice.
        self._permit = None
        try:
            recipients, directory, policy = self.recipients(event)
            if recipients:
                self._permit = (event, recipients, directory, policy, self.digest(payload))
        except Exception:
            pass
        return payload

    def send_payload(self, payload, delivery_key):
        permit = self._permit
        self._permit = None
        if permit is None:
            return self.gateway.send_payload(payload, delivery_key)
        event, recipients, directory, policy, digest = permit
        try:
            if delivery_key != "change:" + event["event_id"][:25] or self.digest(payload) != digest:
                raise ValueError("unbound_payload")
            if not self.boundary(event):
                raise ValueError("activation_unverified")
            refreshed = self.directory()
            latest_policy = self.policy()
            if (
                refreshed.fingerprint != directory
                or latest_policy.fingerprint != policy
                or latest_policy.recipients(refreshed.resolve(recipients, self.clock()))
                != recipients
            ):
                raise ValueError("mapping_or_policy_changed")
            # Recheck each membership immediately before authorizing the actual POST.
            for ident in recipients.values():
                if (
                    self.guild_member("7000000000000000004", ident).get("user", {}).get("id")
                    != ident
                ):
                    raise ValueError("member_changed")
            if not self.verify_target("7000000000000000004", self.channel_id):
                raise ValueError("destination_unverified")
            final_directory = self.directory()
            final_policy = self.policy()
            if (
                not self.boundary(event)
                or final_directory.fingerprint != directory
                or final_policy.fingerprint != policy
                or final_policy.recipients(final_directory.resolve(recipients, self.clock()))
                != recipients
            ):
                raise ValueError("mapping_or_exclusions_changed_before_post")
        except Exception:
            return self.gateway.send_payload(payload, delivery_key)
        ids = sorted(set(recipients.values()))
        content = " ".join("<@" + ident + ">" for ident in ids)
        if len(content.encode("utf-16-le")) // 2 > 2000:
            return self.gateway.send_payload(payload, delivery_key)
        safe = dict(
            payload,
            content=content,
            allowed_mentions={"parse": [], "users": ids, "roles": [], "replied_user": False},
            flags=0 if payload.get("embeds") else 4,
        )
        # Same nonce, receipt and unknown-outcome semantics as the original gateway.
        # POST exceptions deliberately propagate after the persistent unknown claim.
        message_id = self.gateway.transport.send(
            safe, hashlib.sha256(delivery_key.encode()).hexdigest()[:25]
        )
        if not isinstance(message_id, str) or not message_id.isdecimal():
            raise ValueError("receipt_unknown")
        return message_id


def event_after_boundary(runtime, event, now):
    from sheet_sync import activation_boundary_valid

    if not activation_boundary_valid(runtime, now):
        return False
    row = runtime.worker.journal.db.execute(
        "SELECT seq FROM events WHERE event_id=?", (event.get("event_id"),)
    ).fetchone()
    boundary = runtime.journal.db.execute(
        "SELECT project_seq FROM mention_activation_boundary WHERE id=1"
    ).fetchone()
    return row is not None and boundary is not None and row[0] > boundary[0]
