"""Read-only contract preflight. CLI cannot send, arm, poll, or modify any database."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
from .core import latest_due, render, timestamp
from .startup import WeeklyConfig, future_slot


def export_history(projects_source, database):
    """Reuse the existing weekly-export command; never invoke poll or initialize Journal."""
    script = Path(projects_source).resolve() / "project_bot.py"
    if not script.is_file() or not Path(database).is_file():
        raise ValueError("Source or existing history DB missing")
    result = subprocess.run(
        [sys.executable, "-B", str(script), "--db", str(Path(database).resolve()), "weekly-export"],
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise ValueError("Read-only weekly-export failed; details suppressed")
    try:
        return json.loads(result.stdout.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise ValueError("weekly-export did not return UTF-8 JSON") from None


def preflight(history, config, now):
    slot = latest_due(now)
    report = {
        "mode": "dry_run",
        "posts": 0,
        "armed": False,
        "configuration_enabled": config.enabled,
        "current_slot": slot.isoformat(),
        "first_slot_if_activated_now": future_slot(now).isoformat(),
        "live_ready": False,
        "remaining_checks": [
            "actual_discord_identity_destination_permissions",
            "approved_shared_service_activation",
        ],
    }
    try:
        if timestamp(history["complete_through"]) > now:
            raise ValueError("history watermark is in the future")
        summary = render(history, slot)
    except (ValueError, KeyError, TypeError):
        report.update(history_ready=False, status="history_held", preview=None)
        return report
    report.update(
        history_ready=True,
        status="disabled" if not config.enabled else "dry_run_only",
        delivery_key=summary.key,
        preview=summary.content,
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="Nonsecret weekly JSON configuration")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--history-export", help="Version 1 JSON, not raw JSONL export")
    source.add_argument(
        "--db", help="Existing Projects journal opened by weekly-export in read-only mode"
    )
    parser.add_argument(
        "--projects-source",
        help="Reviewed projects-change-bot source directory; required with --db",
    )
    parser.add_argument(
        "--now", help="Offset-aware clock override for reproducible offline previews"
    )
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        config = WeeklyConfig.from_mapping(
            json.loads(Path(args.config).read_text(encoding="utf-8"))
        )
        if args.db:
            if not args.projects_source:
                raise ValueError("--projects-source required with --db")
            history = export_history(args.projects_source, args.db)
        else:
            history = json.loads(Path(args.history_export).read_text(encoding="utf-8"))
        report = preflight(
            history, config, timestamp(args.now) if args.now else datetime.now(timezone.utc)
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["history_ready"] else 2
    except (ValueError, OSError, subprocess.SubprocessError):
        print(
            json.dumps(
                {
                    "mode": "dry_run",
                    "posts": 0,
                    "armed": False,
                    "status": "startup_check_failed",
                    "live_ready": False,
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
