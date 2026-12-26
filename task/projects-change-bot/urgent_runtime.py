"""Opt-in composition; JSON alone cannot supply creation authority or enable pings."""

from datetime import datetime, timezone
from pathlib import Path
import urgent_alerts as alerts

QUERY = """query($project:ID!,$cursor:String){node(id:$project){... on ProjectV2{id url
 items(first:100,after:$cursor){totalCount pageInfo{hasNextPage endCursor} nodes{id createdAt isArchived
 content{__typename ... on Issue{id title url state} ... on PullRequest{id title url state}
 ... on DraftIssue{id title}}
 fieldValues(first:100){pageInfo{hasNextPage} nodes{__typename
 ... on ProjectV2ItemFieldSingleSelectValue{name optionId field{... on ProjectV2FieldCommon{id name}}}}}
 }}}}}"""
METADATA = """query($project:ID!){node(id:$project){... on ProjectV2{id url
 fields(first:100){pageInfo{hasNextPage} nodes{__typename ... on ProjectV2FieldCommon{id name}
 ... on ProjectV2SingleSelectField{options{id name}}}}}}}"""
QUERY = QUERY.replace(
    "... on ProjectV2ItemFieldSingleSelectValue",
    """... on ProjectV2ItemIssueFieldValue{field{... on ProjectV2FieldCommon{id name}}
 issueFieldValue{__typename ... on IssueFieldSingleSelectValue{id name optionId value
 field{... on IssueFieldSingleSelect{id name}}}}}
 ... on ProjectV2ItemFieldSingleSelectValue""",
)
NATIVE_METADATA = """query($project:ID!,$issueField:ID!){node(id:$project){... on ProjectV2{id url
 fields(first:100){pageInfo{hasNextPage} nodes{__typename ... on ProjectV2FieldCommon{id name}
 ... on ProjectV2SingleSelectField{options{id name}}}}}}
 issue_field:node(id:$issueField){__typename ... on IssueFieldSingleSelect{id name dataType options{id name}}}}"""


def read_snapshot(reader, policy):
    cursor = None
    seen = set()
    items = {}
    expected = None
    while True:
        data = reader.request(
            {"query": QUERY, "variables": {"project": policy.project_id, "cursor": cursor}}
        )
        if data.get("errors"):
            raise ValueError("Partial creation scope")
        project = data["data"]["node"]
        if (project["id"], project["url"]) != (policy.project_id, policy.project_url):
            raise ValueError("Wrong Project")
        connection = project["items"]
        if expected is not None and expected != connection["totalCount"]:
            raise ValueError("Changing scope")
        expected = connection["totalCount"]
        for value in connection["nodes"]:
            if value["id"] in items or value["fieldValues"]["pageInfo"]["hasNextPage"]:
                raise ValueError("Incomplete fields")
            content = value["content"]
            if not content or content["__typename"] not in ("Issue", "PullRequest", "DraftIssue"):
                raise ValueError("Inaccessible content")
            fields = {f["field"]["id"]: f for f in value["fieldValues"]["nodes"] if "field" in f}
            items[value["id"]] = {
                "id": value["id"],
                "content_id": content["id"],
                "created_at": value["createdAt"],
                "title": content["title"],
                "url": content.get("url", policy.project_url),
                "kind": content["__typename"],
                "state": content.get("state"),
                "archived": value["isArchived"],
                "fields": fields,
            }
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            break
        cursor = page["endCursor"]
        if not cursor or cursor in seen:
            raise ValueError("Invalid cursor")
        seen.add(cursor)
    if len(items) != expected:
        raise ValueError("Incomplete scope")
    result = {"project_id": policy.project_id, "items": items}
    alerts.validate_snapshot(result, policy)
    return result


def stable_snapshot(reader, policy):
    first, second = read_snapshot(reader, policy), read_snapshot(reader, policy)
    if first != second:
        raise ValueError("Unstable creation scope")
    return second


class StatusWorker:
    def __init__(self, worker, status, reason):
        self.worker, self.status, self.reason = worker, status, reason

    def tick(self, now, **kwargs):
        result = self.worker.tick(now, **kwargs)
        result["urgent_alerts"] = {"status": self.status, "reason": self.reason, "sent": 0}
        return result

    def close(self):
        self.worker.close()


class PinnedGateway(alerts.Gateway):
    def __init__(self, policy, transport, ledger):
        self.transport, self.ledger, self._sending_key = transport, ledger, None
        super().__init__(policy, self._request)
        transport.bind_urgent_guard(self._authorized)

    def _authorized(self, key):
        if key != self._sending_key:
            return False
        row = self.ledger.db.execute(
            "SELECT status,message_id FROM urgent_deliveries WHERE key=?", (key,)
        ).fetchone()
        return row is not None and row["status"] == "unknown" and row["message_id"] is None

    def _request(self, method, path, payload=None):
        if method == "GET":
            return self.transport(method, path)
        if (
            method != "POST"
            or path != "/channels/" + self.policy.general_channel_id + "/messages"
            or self._sending_key is None
        ):
            raise ValueError("Not an authorized alert POST")
        return self.transport.send_urgent_alert(payload, self._sending_key)

    def send(self, payload, key):
        self._sending_key = key
        try:
            return super().send(payload, key)
        finally:
            self._sending_key = None


class UrgentWorker:
    def __init__(self, worker, ledger, policy, gateway, snapshot, metadata, producer, clock):
        self.worker, self.ledger, self.policy, self.gateway = worker, ledger, policy, gateway
        self.snapshot, self.metadata, self.producer, self.clock = (
            snapshot,
            metadata,
            producer,
            clock,
        )

    def tick(self, now, **kwargs):
        result = self.worker.tick(now, **kwargs)
        if result.get("poll") != "ok":
            result["urgent_alerts"] = {"status": "not_due", "sent": 0}
            return result
        try:
            self.policy.validate_metadata(self.metadata())
            snapshot = self.snapshot()
            actual = self.clock()
            witnesses = self.producer.collect(snapshot, actual)
            self.ledger.observe(snapshot, witnesses, self.policy, actual)
        except Exception:
            result["urgent_alerts"] = {
                "status": "held",
                "reason": "creation_read_unverified",
                "sent": 0,
            }
            return result
        try:
            counts = self.ledger.deliver(
                self.policy, self.gateway, self.snapshot, self.metadata, self.clock()
            )
            result["urgent_alerts"] = dict(status="ok", **counts)
        except Exception:
            result["urgent_alerts"] = {
                "status": "held",
                "reason": "ledger_or_receipt_requires_review",
                "sent": 0,
            }
        return result

    def close(self):
        try:
            self.ledger.close()
        finally:
            self.worker.close()


def configure(
    worker,
    config,
    transport,
    state,
    source,
    worker_module,
    github_token,
    *,
    creation_source=None,
    snapshot_reader=None,
    metadata_reader=None,
    project_id=None,
    project_url=None,
    clock=lambda: datetime.now(timezone.utc),
):
    value = config.get("urgent_alerts", {"enabled": False})
    if isinstance(value, dict) and value.get("mode") == "new_task_event":
        import urgent_events

        return urgent_events.configure(
            worker,
            config,
            transport,
            state,
            source,
            worker_module,
            github_token,
            project_id=project_id,
            project_url=project_url,
            clock=clock,
            metadata_reader=metadata_reader,
        )
    if type(value) is dict and set(value) == {"enabled"} and value["enabled"] is False:
        import urgent_events

        urgent_events.disable(worker)
        return StatusWorker(worker, "disabled", "not_enabled")
    required = {"enabled", "priority_field_id", "urgent_option_id"}
    if (
        not isinstance(value, dict)
        or set(value) not in (required, required | {"issue_field_id"})
        or value["enabled"] is not True
        or not all(
            isinstance(value[k], str) and value[k]
            for k in ("priority_field_id", "urgent_option_id")
        )
        or (
            "issue_field_id" in value
            and (not isinstance(value["issue_field_id"], str) or not value["issue_field_id"])
        )
    ):
        raise ValueError("Invalid urgent configuration")
    # No flag, title/body, API read time, or timestamp coincidence can provide authority.
    if creation_source is None or not callable(getattr(creation_source, "collect", None)):
        return StatusWorker(worker, "held", "creation_source_unavailable")
    expected = Path(source).resolve() / "task/projects-change-bot/urgent_alerts.py"
    if Path(alerts.__file__).resolve() != expected:
        raise ValueError("Unverified urgent module")
    policy = alerts.Policy(
        project_id,
        project_url,
        value["priority_field_id"],
        value["urgent_option_id"],
        config["application_id"],
        config["bot_user_id"],
        config["guild_id"],
        config["channel_id"],
        "一般",
        issue_field_id=value.get("issue_field_id"),
    )
    reader = worker_module.GitHubReader(github_token)

    def metadata():
        variables = {"project": policy.project_id}
        query = METADATA
        if policy.issue_field_id is not None:
            query = NATIVE_METADATA
            variables["issueField"] = policy.issue_field_id
        data = reader.request({"query": query, "variables": variables})
        if data.get("errors"):
            raise ValueError("Partial field metadata")
        result = dict(data["data"]["node"])
        if policy.issue_field_id is not None:
            result["issue_field"] = data["data"]["issue_field"]
        return result

    read_metadata = metadata_reader or metadata
    try:
        policy.validate_metadata(read_metadata())
    except Exception:
        return StatusWorker(worker, "held", "urgent_definition_unverified")
    path = Path(state) / "urgent-alerts.sqlite3"
    if path.is_symlink() or path.exists():
        if path.is_symlink():
            raise ValueError("Symlink urgent ledger rejected")
    ledger = alerts.Ledger(path)
    gateway = PinnedGateway(policy, transport, ledger)
    try:
        if not gateway.verify():
            ledger.close()
            return StatusWorker(worker, "held", "everyone_permission_unverified")
    except Exception:
        ledger.close()
        return StatusWorker(worker, "held", "destination_unverified")
    return UrgentWorker(
        worker,
        ledger,
        policy,
        gateway,
        snapshot_reader or (lambda: stable_snapshot(reader, policy)),
        read_metadata,
        creation_source,
        clock,
    )
