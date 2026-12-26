"""Weekly-only guard for the existing shared Projects worker. No scheduler or I/O transport."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from .core import CHANNEL, GUILD, PROJECT, latest_due, timestamp


@dataclass(frozen=True)
class WeeklyConfig:
    enabled: bool = False
    max_delay_seconds: int = 300

    @classmethod
    def from_mapping(cls, config):
        expected = {
            "schema_version": 1,
            "project_url": PROJECT,
            "guild_id": GUILD,
            "channel_id": CHANNEL,
            "timezone": "Asia/Tokyo",
            "weekday": "Wednesday",
            "hour": 12,
            "minute": 0,
        }
        allowed = set(expected) | {"enabled", "max_delay_seconds"}
        if set(config) != allowed or any(config.get(k) != v for k, v in expected.items()):
            raise ValueError("Unexpected weekly configuration, schedule or destination")
        if type(config["enabled"]) is not bool:
            raise ValueError("enabled must be a boolean")
        delay = config["max_delay_seconds"]
        if type(delay) is not int or not 0 <= delay <= 300:
            raise ValueError("max_delay_seconds must be 0..300")
        return cls(config["enabled"], delay)


def future_slot(now):
    """Strictly future Wednesday noon; first startup never catches up a due slot."""
    return latest_due(now) + timedelta(days=7)


def window_reason(now, slot, first_slot, max_delay_seconds=300):
    latest = latest_due(now)  # also rejects naive clocks
    if slot != latest:
        return "not_current_slot"
    if first_slot is None or slot < first_slot:
        return "not_armed_for_slot"
    if not 0 <= (now - slot).total_seconds() <= max_delay_seconds:
        return "outside_delivery_window"
    return None


class GuardedRenderer:
    """Injected in Worker.weekly_render before run(); ledger remains the only sender."""

    def __init__(self, renderer, db, config, *, clock=lambda: datetime.now(timezone.utc)):
        self.renderer, self.db, self.config, self.clock = renderer, db, config, clock
        self.first_slot = None
        if config.enabled:
            now = clock()
            first = future_slot(now)
            # Same SQLite file as the weekly Ledger, different table. No schema conflict.
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("""CREATE TABLE IF NOT EXISTS weekly_activation (
                    id INTEGER PRIMARY KEY CHECK(id=1), activated_at TEXT NOT NULL,
                    first_slot TEXT NOT NULL)""")
                db.execute(
                    "INSERT OR IGNORE INTO weekly_activation VALUES(1,?,?)",
                    (now.isoformat(), first.isoformat()),
                )
                row = db.execute("SELECT first_slot FROM weekly_activation WHERE id=1").fetchone()
                self.first_slot = timestamp(row[0])
                # A corrupt activation must never silently reset or arm the current week.
                if latest_due(self.first_slot) != self.first_slot:
                    raise ValueError("Invalid persisted weekly activation")
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def __call__(self, history, slot):
        if not self.config.enabled:
            raise ValueError("weekly_disabled")
        now = self.clock()
        reason = window_reason(now, slot, self.first_slot, self.config.max_delay_seconds)
        if reason:
            raise ValueError(reason)
        if timestamp(history["complete_through"]) > now:
            raise ValueError("history watermark is in the future")
        return self.renderer(history, slot)


def attach_weekly_guard(worker, config, *, clock=lambda: datetime.now(timezone.utc)):
    """Use on the EXISTING build_worker result before its first tick, never add another loop.

    This is a weekly gate only. The approved launcher must independently keep the whole
    shared service disabled until change notifications and Discord access are ready.
    """
    if isinstance(worker.weekly_render, GuardedRenderer):
        raise ValueError("Weekly guard already attached")
    worker.weekly_render = GuardedRenderer(
        worker.weekly_render, worker.weekly_ledger.db, config, clock=clock
    )
    return worker
