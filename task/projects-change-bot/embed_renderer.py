"""Human-readable, bounded ordinary Project change embeds. No mention authority."""

import re
from datetime import datetime
from urllib.parse import urlsplit
from issue_links import links

LABELS = {
    "title": "タイトル",
    "state": "状態",
    "assignees": "担当者",
    "labels": "ラベル",
    "milestone": "マイルストーン",
    "archived": "アーカイブ",
    "kind": "種類",
    "url": "リンク",
}
KINDS = {
    "added": "Projectsに追加",
    "removed": "Projectsから削除",
    "changed": "Projectsを更新",
    "source_changed": "GitHubの変更",
}


def units(value):
    return len(value.encode("utf-16-le", errors="replace")) // 2


def bound(value, limit):
    value = value.encode("utf-16-le", errors="replace").decode("utf-16-le")
    return (
        value
        if units(value) <= limit
        else value.encode("utf-16-le")[: max(0, limit - 1) * 2].decode("utf-16-le", errors="ignore")
        + "…"
    )


def text(value, limit=420):
    value = str(value).replace("@", "＠")
    value = "".join(c for c in value if c in "\n\t" or ord(c) >= 32 and ord(c) != 127)
    value = re.sub(r"([\\`*_~|<>\[\]])", r"\\\1", value)
    return bound(value.strip() or "未設定", limit)


def scalar(value, depth=0):
    if value is None:
        return "未設定"
    if value is True:
        return "はい"
    if value is False:
        return "いいえ"
    if isinstance(value, str):
        return {"OPEN": "未完了", "CLOSED": "完了", "MERGED": "マージ済み"}.get(value, value)
    if isinstance(value, (int, float)):
        return str(value)
    if depth > 3:
        return "詳細はリンク先を参照"
    if isinstance(value, list):
        if not value:
            return "なし"
        items = [scalar(v, depth + 1) for v in value[:8]]
        return "、".join(items) + (" ほか" + str(len(value) - 8) + "件" if len(value) > 8 else "")
    if isinstance(value, dict):
        for key in ["login", "name", "title", "date", "text", "number"]:
            if key in value:
                return scalar(value[key], depth + 1)
        entries = [
            str(k) + ": " + scalar(v, depth + 1)
            for k, v in sorted(value.items())
            if k not in ["__typename", "field", "id"]
        ]
        return " / ".join(entries[:6]) or "未設定"
    return "詳細はリンク先を参照"


def safe_url(value, project_url):
    if isinstance(value, str):
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https"
            and parsed.netloc == "github.com"
            and not parsed.username
            and len(value) <= 500
            and not any(ord(c) < 33 for c in value)
            and (
                re.fullmatch(r"/example-org/example-repo/(issues|pull)/[1-9][0-9]*", parsed.path)
                or value == project_url
            )
        ):
            return value
    return project_url


def title_field(name):
    return isinstance(name, str) and name.strip().casefold() in ("title", "タイトル")


def status_meaning(value):
    if not isinstance(value, str):
        return None
    # Deliberately small vocabulary; active/custom workflow phases are not OPEN.
    return {
        "open": "OPEN",
        "todo": "OPEN",
        "to do": "OPEN",
        "未完了": "OPEN",
        "closed": "CLOSED",
        "done": "CLOSED",
        "完了": "CLOSED",
    }.get(value.strip().casefold())


def status_mirrors_state(left, right, before, after, kind, state_changed):
    values = [v for v in (left, right) if v is not None]
    if not values or any(
        v.get("__typename") != "ProjectV2ItemFieldSingleSelectValue"
        or not isinstance((v.get("field") or {}).get("name"), str)
        or v["field"]["name"].strip().casefold() not in ("status", "状態")
        for v in values
    ):
        return False
    if kind == "added":
        return (
            after.get("state") == "CLOSED"
            and right is not None
            and status_meaning(right.get("name")) == "CLOSED"
        )
    return (
        kind == "changed"
        and state_changed
        and left is not None
        and right is not None
        and status_meaning(left.get("name")) == before.get("state") in ("OPEN", "CLOSED")
        and status_meaning(right.get("name")) == after.get("state") in ("OPEN", "CLOSED")
    )


def initial_value_is_useful(key, value):
    if key in ("title", "url", "id", "_display"):
        return False
    if key == "kind":
        return value not in (None, "Issue")
    if key == "state":
        return value not in (None, "OPEN")
    if key == "archived":
        return value is True
    return value not in (None, [], {}, "")


def changes_for(event, before, after, kind):
    source_diffs = [
        (
            s.get("label", "Issue本文・コメントの変更"),
            s.get("before_preview"),
            s.get("after_preview") or "本文なし",
        )
        for s in event.get("source_changes", [])
    ]
    if kind == "source_changed":
        return source_diffs
    changes = []
    keys = event.get("changed_fields", [])
    if not keys and kind in ("added", "removed"):
        keys = ["state", "assignees", "labels", "milestone", "archived", "kind", "fields"]
    title_changed = (
        kind == "changed" and "title" in keys and before.get("title") != after.get("title")
    )
    if title_changed:
        changes.append((LABELS["title"], before.get("title"), after.get("title")))
    for key in keys:
        if key == "fields":
            left, right = before.get("fields") or {}, after.get("fields") or {}
            for field_id in sorted(left.keys() | right.keys()):
                a, b = left.get(field_id), right.get(field_id)
                if a == b:
                    continue
                value = b or a or {}
                name = (value.get("field") or {}).get("name") or "カスタム項目"
                if status_mirrors_state(
                    a,
                    b,
                    before,
                    after,
                    kind,
                    "state" in keys and before.get("state") != after.get("state"),
                ):
                    continue
                if kind == "added" and (
                    not isinstance(b, dict)
                    or not any(
                        k in b and b[k] not in (None, "")
                        for k in ("text", "name", "title", "date", "number")
                    )
                ):
                    continue
                if title_field(name):
                    # Suppress only a proven mirror of the canonical item title.
                    # A similarly named custom field with different data stays visible.
                    mirrored = scalar(a) == scalar(before.get("title")) and scalar(b) == scalar(
                        after.get("title")
                    )
                    if mirrored and kind in ("added", "changed"):
                        continue
                    name = LABELS["title"] + "（Projectsフィールド）"
                changes.append((name, a, b))
        elif key not in ("id", "_display") and before.get(key) != after.get(key):
            if title_changed and key == "title":
                continue
            if kind == "added" and not initial_value_is_useful(key, after.get(key)):
                continue
            changes.append((LABELS.get(key, key), before.get(key), after.get(key)))
    return changes + source_diffs


def render_embed(event, project_url):
    before = event.get("before") or {}
    after = event.get("after") or {}
    item = after or before
    kind = event.get("kind", "changed")
    label = KINDS.get(kind, "Projectsの変更")
    reference = links(item, project_url, removed=kind == "removed")
    url = reference["primary"]
    if reference["label"]:
        label += " · " + reference["label"]
    ref_value = "[Projectsで開く](" + reference["project"] + ")"
    if reference["issue"]:
        ref_value = (
            "[" + text(reference["label"], 120) + "](" + reference["issue"] + ")\n" + ref_value
        )
    for index, source in enumerate(event.get("source_changes", [])[:3], 1):
        origin = source.get("url", "")
        issue = source.get("issue_url", "")
        if reference["issue"] == issue and (
            origin == issue or re.fullmatch(re.escape(issue) + r"#issuecomment-[1-9][0-9]*", origin)
        ):
            candidate = "[変更箇所" + str(index) + "を開く](" + origin + ")\n" + ref_value
            if units(candidate) <= 1000:
                ref_value = candidate
    embed = {
        "title": bound(label, 256),
        "description": text(item.get("title") or "タイトルなし", 700),
        "url": url,
        "color": {"added": 0x2ECC71, "removed": 0xE74C3C}.get(kind, 0x3498DB),
        "fields": [],
        "footer": {"text": "変更ID: " + bound(str(event.get("event_id", "未設定")), 100)},
    }
    changes = changes_for(event, before, after, kind)
    budget = (
        5800
        - units(embed["title"])
        - units(embed["description"])
        - units(embed["footer"]["text"])
        - units(ref_value)
        - units("参照")
    )
    omitted = 0
    for name, left, right in changes:
        name = text(name, 128)
        value = (
            text(scalar(right), 700)
            if kind == "added" or event.get("source_changes") and left is None
            else "**変更前**\n"
            + text(scalar(left), 300)
            + "\n**変更後**\n"
            + text(scalar(right), 300)
        )
        value = bound(value, 800)
        size = units(name) + units(value)
        if len(embed["fields"]) >= 20 or size > budget - 150:
            omitted += 1
            continue
        embed["fields"].append({"name": name, "value": value, "inline": False})
        budget -= size
    if omitted:
        embed["fields"].append(
            {
                "name": "その他の変更",
                "value": str(omitted) + "項目。完全な内容はリンク先で確認してください。",
                "inline": False,
            }
        )
    embed["fields"].append({"name": "参照", "value": ref_value, "inline": False})
    stamp = event.get("observed_at")
    if isinstance(stamp, str):
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                embed["timestamp"] = parsed.isoformat()
        except ValueError:
            pass
    return {
        "embeds": [embed],
        "allowed_mentions": {"parse": [], "users": [], "roles": [], "replied_user": False},
        "flags": 0,
    }
