from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9), "JST")
PROJECT = "https://github.com/orgs/example-org/projects/3"
GUILD = "7000000000000000004"
CHANNEL = "7000000000000000005"


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamps must include a UTC offset")
    return result


def latest_due(now):
    """Latest Wednesday noon JST, including a slot exactly at now."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(JST)
    slot = (local - timedelta(days=(local.weekday() - 2) % 7)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    return slot if slot <= local else slot - timedelta(days=7)


@dataclass(frozen=True)
class Summary:
    key: str
    content: str


def render(history, slot):
    """Pure JSON-compatible history -> deterministic Discord plain text."""
    if slot.tzinfo is None:
        raise ValueError("slot must be timezone-aware")
    slot = slot.astimezone(JST)
    if slot.weekday() != 2 or (slot.hour, slot.minute, slot.second, slot.microsecond) != (
        12,
        0,
        0,
        0,
    ):
        raise ValueError("slot must be Wednesday 12:00 JST")
    if history.get("schema_version") != 1 or history.get("project_url") != PROJECT:
        raise ValueError("unsupported history version or project")
    start = (slot - timedelta(days=slot.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    observed = timestamp(history["observation_started_at"])
    complete = timestamp(history["complete_through"])
    if complete < slot:
        raise ValueError("history watermark has not reached delivery slot")
    if observed > complete:
        raise ValueError("observation starts after watermark")
    if observed > slot:
        raise ValueError("observation has not begun at delivery slot")
    if observed > start:
        raise ValueError("history does not cover Monday 00:00 through Wednesday 12:00")
    unique = {}
    for event in history["events"]:
        identity = event["event_id"]
        if not isinstance(identity, str) or not identity:
            raise ValueError("event_id must be nonempty")
        if identity in unique and unique[identity] != event:
            raise ValueError("conflicting duplicate event_id")
        unique[identity] = event
    selected = []
    for event in unique.values():
        at = timestamp(event["occurred_at"])
        if at < observed or at > complete:
            raise ValueError("event outside observed history coverage")
        if event["kind"] not in ("baseline", "field_changed", "item_added", "item_removed"):
            raise ValueError("unknown event kind")
        if start <= at <= slot and event["kind"] != "baseline":
            selected.append(event)
    selected.sort(key=lambda e: (timestamp(e["occurred_at"]), e["event_id"]))
    lines = [
        "進捗管理：今週のProjects変更",
        f"集計：{start:%Y/%m/%d %H:%M}〜{slot:%Y/%m/%d %H:%M} JST（月曜00:00から水曜12:00配信時点まで）",
        PROJECT,
    ]
    if observed > start:
        lines.append(
            f"※観測開始：{observed.astimezone(JST):%Y/%m/%d %H:%M} JST。開始前の変更は不明です。"
        )
    if not selected:
        lines.append("観測範囲内の変更はありません。")
    else:
        lines.append(f"変更：{len(selected)}件")
        for event in selected:
            title = safe(event["item"]["title"])
            if event["kind"] == "field_changed":
                field = {"status": "状態", "due_date": "期限", "assignees": "担当"}.get(
                    event["field"], safe(event["field"])
                )
                detail = f"{field}：{value(event['before'])} → {value(event['after'])}"
            else:
                detail = "追加" if event["kind"] == "item_added" else "削除"
            at = timestamp(event["occurred_at"]).astimezone(JST)
            lines.append(f"・{at:%m/%d %H:%M} {title} — {detail}")
    # One bounded message preserves atomic delivery semantics; detailed history stays upstream.
    content = "\n".join(lines)
    if len(content.encode("utf-16-le")) // 2 > 1900:
        compact = lines[:4] + [f"変更：{len(selected)}件（詳細はProjectsで確認してください）"]
        content = "\n".join(compact)
    return Summary(f"project-3:weekly:{start:%Y-%m-%d}", content)


def safe(text):
    # Prevent source-controlled mentions and formatting from becoming instructions.
    return (
        str(text).replace("@", "＠").replace("\n", " ").replace("\r", " ").replace("`", "｀")[:180]
    )


def value(data):
    if data is None or data == [] or data == "":
        return "未設定"
    return safe(", ".join(map(str, data)) if isinstance(data, list) else data)
