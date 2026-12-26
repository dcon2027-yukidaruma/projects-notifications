"""Read-only-source snapshot preparation. No credentials, SSH, scheduler or live activation.

SHA-256 checks integrity, NOT source authentication. The source callbacks and private transfer
must themselves be approved/authenticated. loaded_at is the start of a real successful read;
opening/copying/verifying an artifact never refreshes it.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

from mention_adapter import Directory, Hold, SHEET_ID


def utc_clock():
    return datetime.now(timezone.utc)


def _column(index):
    value = ""
    while index:
        index, digit = divmod(index - 1, 26)
        value = chr(65 + digit) + value
    return value


@dataclass(frozen=True)
class SnapshotArtifact:
    payload: bytes
    sha256: str


def capture_snapshot(metadata_read, range_read, *, clock=utc_clock):
    """Callbacks MUST perform actual authorized source reads, not return cached payloads.

    metadata_read() -> Sheets metadata structuredContent.
    range_read(sheet_name, bounded_cell_range) -> {range, values}; source fixed to SHEET_ID
    by the caller's authorized connector/request. No arbitrary URL or destination is accepted.
    """
    started = clock()
    if started.tzinfo is None:
        raise Hold("Source clock requires timezone")
    meta = metadata_read()
    if meta.get("spreadsheetId") != SHEET_ID:
        raise Hold("Wrong source spreadsheet")
    sheets = [
        s["properties"] for s in meta.get("sheets", []) if s["properties"].get("sheetId") == 0
    ]
    if len(sheets) != 1 or sheets[0].get("title") != "Sheet1" or sheets[0].get("hidden"):
        raise Hold("Wrong source tab")
    grid = sheets[0]["gridProperties"]
    rows, columns = grid["rowCount"], grid["columnCount"]
    if not (1 <= rows <= 5000 and 1 <= columns <= 52):
        raise Hold("Source bounds exceed reviewed limits")

    def read(cell_range):
        result = range_read("Sheet1", cell_range)
        if result.get("range") not in ("Sheet1!" + cell_range, "'Sheet1'!" + cell_range):
            raise Hold("Source response range mismatch")
        return result.get("values", [])

    header_rows = read(f"A1:{_column(columns)}1")
    if len(header_rows) != 1:
        raise Hold("Source headers incomplete")
    header = header_rows[0]
    if header.count("GitHub") != 1 or header.count("DiscordのID") != 1:
        raise Hold("Source headers ambiguous")
    gh, dc = (_column(header.index(name) + 1) for name in ("GitHub", "DiscordのID"))
    github = read(f"{gh}1:{gh}{rows}")
    discord = read(f"{dc}1:{dc}{rows}")
    if (
        not github
        or not discord
        or github[0] != ["GitHub"]
        or discord[0] != ["DiscordのID"]
        or any(len(row) > 1 for row in github + discord)
        or max(len(github), len(discord)) > rows
    ):
        raise Hold("Source column shape or headers changed")

    def cell(values, index):
        return values[index][0] if index < len(values) and values[index] else ""

    minimal = [["GitHub", "DiscordのID"]] + [
        [cell(github, i), cell(discord, i)] for i in range(1, max(len(github), len(discord)))
    ]
    ended = clock()
    if ended.tzinfo is None or not timedelta(0) <= ended - started <= timedelta(minutes=10):
        raise Hold("Source read too slow or clock inconsistent")
    # Preserve blanks/duplicates verbatim; never launder them into valid mappings.
    Directory(minimal, loaded_at=started).resolve([], ended)
    value = {
        "source_id": SHEET_ID,
        "sheet": "Sheet1",
        "loaded_at": started.isoformat(),
        "rows": minimal,
    }
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return SnapshotArtifact(payload, hashlib.sha256(payload).hexdigest())


def verify_snapshot(payload, expected_sha256, now):
    if (
        not isinstance(expected_sha256, str)
        or hashlib.sha256(payload).hexdigest() != expected_sha256
        or len(payload) > 65536
    ):
        raise Hold("Snapshot checksum/size mismatch")
    value = json.loads(payload)
    if set(value) != {"source_id", "sheet", "loaded_at", "rows"}:
        raise Hold("Snapshot schema mismatch")
    directory = Directory(
        value["rows"],
        loaded_at=datetime.fromisoformat(value["loaded_at"]),
        source_id=value["source_id"],
        sheet=value["sheet"],
    )
    directory.resolve([], now)
    return directory


class VerifiedSnapshotProvider:
    """Uses the launcher's existing private_json security checks; never reads secrets.

    private_read(path) must enforce file owner, 0600, parent 0700, regular/no-symlink,
    bounded size and no redirected path. The caller freezes a source checksum receipt
    for this non-posting verification; this class does not authorize a continuous sync.
    """

    def __init__(self, snapshot_path, private_read, expected_sha256, *, clock=utc_clock):
        self.path, self.private_read = Path(snapshot_path), private_read
        self.expected_sha256, self.clock = expected_sha256, clock

    def __call__(self):
        value = self.private_read(self.path)
        payload = json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return verify_snapshot(payload, self.expected_sha256, self.clock())


def verified_recipient_ids(directory, policy, now):
    """For PinnedDiscord's membership guard only, not event recipient resolution.

    The event's own Directory.resolve still holds any requested blank/ambiguous login.
    A different blank row must not prevent all other verified IDs being checked.
    """
    candidates = [
        login
        for login in policy.logins(tuple(directory.entries))
        if directory.entries.get(login) and login not in directory.ambiguous
    ]
    verified = directory.resolve(candidates, now)
    return frozenset(policy.recipients(verified).values())
