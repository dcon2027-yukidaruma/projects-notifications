"""External API/clock fixtures shared by distinct integration and E2E drivers.

Business components are never stubbed. The VM's existing private state is arranged
using the documented nonposting migration functions before the service is run.
"""

import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "runtime"),
    str(ROOT / "deploy"),
    str(ROOT / "task/projects-change-bot"),
    str(ROOT / "task-2"),
]
from private_bindings import application  # noqa: E402


def fake_bindings(schema):
    result = {}
    for index, (token, kind) in enumerate(sorted(schema.items()), 1):
        result[token] = {
            "discord_id": str(9_000_000_000_000_000_000 + index),
            "github_node": "PVT_test_" + str(index),
            "hex8": f"{10000000 + index:08x}",
            "slug": "test-org" if token == "example-org" else "test-repo",
            "sheet_id": "TEST_PRIVATE_SHEET_FIXTURE_" + str(index),
            "service_account": "test-reader@test-project.iam.gserviceaccount.com",
            "sha256": "f" * 64,
        }[kind]
    return result


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class Clock(datetime):
    value = datetime(2030, 1, 2, 2, 50, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.value.astimezone(tz) if tz else cls.value.replace(tzinfo=None)


class Stop:
    def __init__(self, world, actions):
        self.world, self.actions, self.index = world, actions, 0
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, seconds):
        if self.world.presence_enabled:
            self.world.gateway_finished.wait(2)
        if self.index >= len(self.actions):
            self.stopped = True
            return True
        Clock.value += timedelta(seconds=300)
        self.actions[self.index](self.world)
        self.index += 1
        return False


class World:
    def __init__(self, directory, *, sheets=True, root=None):
        self.root = Path(root).resolve() if root is not None else ROOT
        self.home = Path(directory).resolve()
        self.private = self.home / ".config/dcon-projects"
        self.state = self.home / ".local/state/dcon-projects"
        self.private.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.bindings = fake_bindings(
            json.loads((self.root / "runtime/bindings.schema.json").read_text())
        )
        self.sheets = sheets
        if sheets:
            keydir = self.private / "sheet-reader-rsa2048"
            keydir.mkdir(mode=0o700)
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=temporary-test-only",
                    "-keyout",
                    str(keydir / "private-key.pem"),
                    "-out",
                    str(keydir / "public-certificate.pem"),
                ],
                check=True,
                capture_output=True,
            )
            for path in keydir.iterdir():
                path.chmod(0o600)
            der = ssl.PEM_cert_to_DER_cert((keydir / "public-certificate.pem").read_text())
            self.bindings["0" * 64] = hashlib.sha256(der).hexdigest()
        save(self.private / "bindings.json", {"version": 1, "replacements": self.bindings})
        self.posts, self.calls = [], []
        self.items, self.documents = {}, {}
        self.hidden_items = set()
        self.scope_pages = False
        self.graph_queries = []
        self.comments = {}
        self.fault = None
        self.overwrites = []
        self.urgent_mode = "new_task_event"
        self.creation_source = None
        self.creation_records = {}
        self.presence_enabled = False
        self.gateway_mode = "ready"
        self.gateway_connections = 0
        self.gateway_finished = threading.Event()
        self.reminder = "9000000000000000999"
        self.user = "9000000000000000888"
        self.blocked = "9000000000000000777"
        self.priority_field, self.issue_field, self.urgent = (
            "PVTSSF_TEST_PRIORITY",
            "IFSS_TEST_PRIORITY",
            "IFSSO_TEST_URGENT",
        )
        Clock.value = datetime(2030, 1, 2, 2, 50, tzinfo=timezone.utc)

    def modules(self, app, initialize=True, config_path=None):
        import importlib

        self.app = app
        for name in (
            "project_bot",
            "worker",
            "deadline_reminders",
            "deadline_runtime",
            "directory_provider",
            "sheet_sync",
            "mention_adapter",
            "mention_runtime",
            "mention_exclusions",
            "unified_mentions",
            "inline_assignments",
            "urgent_events",
            "urgent_runtime",
            "urgent_alerts",
            "weekly_progress.core",
            "weekly_progress.delivery",
            "weekly_progress.startup",
            "weekly_progress.integration",
        ):
            module = importlib.import_module(name)
            setattr(self, name.replace(".", "_"), module)
        self.config = {
            "enabled": True,
            "targets_verified": True,
            "source_revision": app.REVISION,
            "application_id": app.APPLICATION,
            "bot_user_id": app.APPLICATION,
            "guild_id": app.GUILD,
            "channel_id": app.CHANNEL,
            "projects_channel_id": app.PROJECTS_CHANNEL,
            "weekly": {
                "schema_version": 1,
                "project_url": self.project_bot.PROJECT_URL,
                "guild_id": app.GUILD,
                "channel_id": app.CHANNEL,
                "timezone": "Asia/Tokyo",
                "weekday": "Wednesday",
                "hour": 12,
                "minute": 0,
                "enabled": True,
                "max_delay_seconds": 300,
            },
            "mentions": {"enabled": True, "assignment_mode": "inline"},
            "presence": {"enabled": self.presence_enabled},
            "sheet_sync": {"enabled": True, "key_id": "a" * 40}
            if self.sheets
            else {"enabled": False},
            "deadline_reminders": {
                "enabled": True,
                "channel_id": self.reminder,
                "targets_verified": True,
            },
            "urgent_alerts": {
                "enabled": True,
                "mode": "new_task_event",
                "priority_field_id": self.priority_field,
                "issue_field_id": self.issue_field,
                "urgent_option_id": self.urgent,
            },
        }
        if self.urgent_mode == "witness":
            self.config["urgent_alerts"].pop("mode")
        if not initialize:
            self.config = json.loads(
                Path(config_path or self.private / "config.json").read_text(encoding="utf-8")
            )
            return
        save(self.private / "config.json", self.config)
        save(
            self.private / "mention-exclusions.json",
            {"version": 1, "github_logins": ["blocked-user"], "discord_user_ids": [self.blocked]},
        )
        if not self.sheets:
            save(
                self.private / "mention-directory.json",
                {
                    "source_id": "gsheet:" + self.mention_adapter.SHEET_ID + ":Sheet1",
                    "sheet": "Sheet1",
                    "loaded_at": Clock.value.isoformat(),
                    "rows": [
                        ["GitHub", "Discord\u306eID"],
                        ["alice", self.user],
                        ["blocked-user", self.blocked],
                    ],
                },
            )
        self.add(1, urgent=False, old=True)

    def metadata(self):
        d = self.deadline_reminders
        return {
            "id": self.project_bot.PROJECT_ID,
            "url": self.project_bot.PROJECT_URL,
            "title": "Progress",
            "fields": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [
                    {
                        "id": d.TARGET_FIELD,
                        "name": "Target date",
                        "dataType": "DATE",
                        "__typename": "ProjectV2Field",
                    },
                    {
                        "id": d.STATUS_FIELD,
                        "name": "Status",
                        "__typename": "ProjectV2SingleSelectField",
                        "options": [{"id": k, "name": v} for k, v in d.STATUSES.items()],
                    },
                    {
                        "id": self.priority_field,
                        "name": "Priority",
                        "__typename": "ProjectV2SingleSelectField",
                        "options": [],
                    },
                ],
            },
        }

    def add(self, number, urgent=False, old=False):
        p, d = self.project_bot, self.deadline_reminders
        owner = p.PROJECT_URL.split("/")[4]
        created = Clock.value - timedelta(days=2) if old else Clock.value - timedelta(seconds=2)
        content = {
            "__typename": "Issue",
            "id": "CONTENT_" + str(number),
            "number": number,
            "repository": {"nameWithOwner": owner + "/test-repo"},
            "createdAt": created.isoformat(),
            "title": "Task " + str(number),
            "url": "https://github.com/" + owner + "/test-repo/issues/" + str(number),
            "state": "OPEN",
            "assignees": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "milestone": None,
        }
        self.items[number] = {
            "id": "ITEM_" + str(number),
            "fullDatabaseId": str(10000000 + number),
            "createdAt": (created + timedelta(seconds=1)).isoformat(),
            "type": "ISSUE",
            "isArchived": False,
            "content": content,
            "fieldValues": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [
                    {
                        "__typename": "ProjectV2ItemFieldSingleSelectValue",
                        "field": {"id": d.STATUS_FIELD, "name": "Status"},
                        "name": next(iter(d.STATUSES.values())),
                        "optionId": next(iter(d.STATUSES)),
                    },
                    {
                        "__typename": "ProjectV2ItemFieldDateValue",
                        "field": {"id": d.TARGET_FIELD, "name": "Target date"},
                        "date": (Clock.value + timedelta(days=2)).date().isoformat(),
                    },
                    {
                        "__typename": "ProjectV2ItemIssueFieldValue",
                        "field": {"id": self.priority_field, "name": "Priority"},
                        "issueFieldValue": {
                            "__typename": "IssueFieldSingleSelectValue",
                            "id": "VALUE_" + str(number),
                            "field": {"id": self.issue_field, "name": "Priority"},
                            "optionId": self.urgent if urgent else "normal",
                            "name": "Urgent" if urgent else "Medium",
                            "value": "Urgent" if urgent else "Medium",
                        },
                    },
                ],
            },
        }
        self.documents[number] = {
            "node_id": "CONTENT_" + str(number),
            "html_url": content["url"],
            "created_at": created.isoformat(),
            "updated_at": Clock.value.isoformat(),
            "body": "",
            "body_html": "",
            "body_text": "",
            "comments": 0,
        }
        # Immutable fake transaction event, captured at creation, never derived
        # from a later collection's edited Priority value.
        self.creation_records[number] = {
            "event_id": "fixture-create-" + str(number),
            "project_id": p.PROJECT_ID,
            "item_id": self.items[number]["id"],
            "content_id": content["id"],
            "created_at": self.items[number]["createdAt"],
            "priority_field_id": self.priority_field,
            "initial_option_id": self.urgent if urgent else "normal",
            "issue_field_id": self.issue_field,
        }

    def graph(self, query, variables=None):
        self.graph_queries.append(query)
        variables = variables or {}
        project = self.metadata()
        identity = {"id": project["id"], "url": project["url"]}

        def membership(number):
            value = self.items[number]
            return {"id": value["id"], "isArchived": value["isArchived"], "project": identity}

        if "repository(owner:" in query:
            if self.fault == "reverse_partial":
                return {"errors": [{"message": "fake reverse partial"}]}
            issues = []
            for number, value in self.items.items():
                content = value["content"]
                if content.get("__typename") != "Issue":
                    continue
                members = [membership(number)]
                if self.scope_pages and number in self.hidden_items:
                    members = [
                        {
                            "id": "OTHER_" + str(number),
                            "isArchived": False,
                            "project": {
                                "id": "OTHER_PROJECT",
                                "url": "https://github.com/orgs/test-org/projects/9",
                            },
                        }
                    ]
                issues.append(
                    {
                        "id": content["id"],
                        "url": content["url"],
                        "projectItems": {
                            "totalCount": 2
                            if self.scope_pages and number in self.hidden_items
                            else 1,
                            "nodes": members,
                            "pageInfo": {
                                "hasNextPage": bool(
                                    self.scope_pages and number in self.hidden_items
                                ),
                                "endCursor": "membership-1",
                            },
                        },
                    }
                )
            offset = int(variables.get("cursor") or 0)
            size = 1 if self.scope_pages else max(1, len(issues))
            nodes = issues[offset : offset + size]
            return {
                "data": {
                    "repository": {
                        "nameWithOwner": self.project_bot.PROJECT_URL.split("/")[4] + "/test-repo",
                        "issues": {
                            "totalCount": len(issues),
                            "nodes": nodes,
                            "pageInfo": {
                                "hasNextPage": offset + size < len(issues),
                                "endCursor": str(offset + size),
                            },
                        },
                    }
                }
            }
        if "projectItems(first:100,after:" in query:
            number = next(
                n for n, v in self.items.items() if v["content"]["id"] == variables["issue"]
            )
            content = self.items[number]["content"]
            return {
                "data": {
                    "node": {
                        "id": content["id"],
                        "url": content["url"],
                        "projectItems": {
                            "totalCount": 2,
                            "nodes": [membership(number)],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    }
                }
            }
        if "nodes(ids:$ids)" in query:
            nodes = [
                dict(copy.deepcopy(value), project=identity)
                for value in self.items.values()
                if value["id"] in variables["ids"]
            ]
            if self.fault == "direct_wrong_project":
                nodes[0]["project"] = {"id": "OTHER", "url": identity["url"]}
            return {"data": {"nodes": nodes}}
        listed = [value for number, value in self.items.items() if number not in self.hidden_items]
        project["items"] = {
            "totalCount": len(listed),
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": copy.deepcopy(listed),
        }
        if self.fault == "wrong_project":
            project["id"] = "wrong"
        if self.fault == "partial":
            return {"errors": [{"message": "fixture partial"}]}
        if self.fault == "truncated":
            project["items"]["pageInfo"]["hasNextPage"] = True
        if self.fault == "count":
            project["items"]["totalCount"] += 1
        if self.fault == "null_content":
            project["items"]["nodes"][0]["content"] = None
        if self.fault == "nested_truncated":
            project["items"]["nodes"][0]["fieldValues"]["pageInfo"]["hasNextPage"] = True
        if self.fault == "duplicate_item":
            project["items"]["nodes"].append(project["items"]["nodes"][0])
            project["items"]["totalCount"] += 1
        if "issue_field:node" in query:
            return {
                "data": {
                    "node": project,
                    "issue_field": {
                        "__typename": "IssueFieldSingleSelect",
                        "id": self.issue_field,
                        "name": "Priority",
                        "dataType": "SINGLE_SELECT",
                        "options": [{"id": self.urgent, "name": "Urgent"}],
                    },
                }
            }
        if "node(id:$project)" in query:
            return {"data": {"node": project}}
        return {"data": {"organization": {"projectV2": project}}}

    def api(self, request, timeout=None):
        import urllib.parse

        url = request.full_url if hasattr(request, "full_url") else str(request)
        method = request.get_method() if hasattr(request, "get_method") else "GET"
        data = (
            json.loads(request.data)
            if getattr(request, "data", None) and "graphql" in url
            else None
        )
        self.calls.append((method, url))
        if "api.github.com/graphql" in url:
            result = self.graph(data["query"], data.get("variables"))
        elif "api.github.com/users/" in url:
            login = url.rsplit("/", 1)[-1]
            result = {"id": 123, "login": login}
        elif "api.github.com/repos/" in url:
            path = urllib.parse.urlsplit(url).path
            number = int(path.split("/issues/")[1].split("/")[0])
            result = (
                self.comments.get(number, [])
                if path.endswith("/comments")
                else self.documents[number]
            )
            if self.fault == "source_unavailable":
                raise TimeoutError("fake source unavailable")
        elif "discord.com/api/v10" in url:
            path = url.split("/api/v10")[1]
            if method == "POST":
                payload = json.loads(request.data)
                self.posts.append((path, payload))
                if self.fault == "response_lost":
                    raise TimeoutError("fake response lost after accepted")
                result = {"id": str(1000 + len(self.posts)), "channel_id": path.split("/")[2]}
                if self.fault == "wrong_receipt":
                    result["channel_id"] = "9000000000000000000"
            elif path == "/applications/@me":
                result = {"id": self.app.APPLICATION}
            elif path == "/users/@me":
                result = {"id": self.app.APPLICATION, "bot": True}
            elif path == "/gateway/bot":
                result = {
                    "url": "wss://gateway.discord.gg",
                    "session_start_limit": {"remaining": 100},
                }
            elif path.startswith("/channels/"):
                ident = path.split("/")[2]
                result = {
                    "id": ident,
                    "guild_id": self.app.GUILD,
                    "type": 0,
                    "name": "\u4e00\u822c"
                    if ident == self.app.CHANNEL
                    else "\u30ea\u30de\u30a4\u30f3\u30c9"
                    if ident == self.reminder
                    else "progress",
                    "permission_overwrites": self.overwrites,
                }
            elif path.endswith("/roles"):
                permissions = self.urgent_alerts.REQUIRED_PERMISSIONS
                if self.fault == "no_everyone":
                    permissions &= ~(1 << 17)
                result = [{"id": self.app.GUILD, "permissions": str(permissions)}]
            elif "/members/" in path:
                result = {"user": {"id": path.rsplit("/", 1)[-1]}, "roles": []}
            else:
                result = {"id": self.app.GUILD, "owner_id": "not-bot"}
        elif url == self.sheet_sync.TOKEN_URL:
            result = {
                "access_token": "fake-google-access",
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        elif url.startswith(self.sheet_sync.API + "?"):
            if self.fault == "sheet_unavailable":
                raise TimeoutError("fake sheet unavailable")
            result = {
                "spreadsheetId": self.sheet_sync.SHEET,
                "sheets": [
                    {
                        "properties": {
                            "sheetId": 0,
                            "title": "Sheet1",
                            "hidden": False,
                            "gridProperties": {"rowCount": 3, "columnCount": 2},
                        }
                    }
                ],
            }
        elif url.startswith(self.sheet_sync.API + "/values/"):
            cells = urllib.parse.unquote(url.split("/values/")[1].split("?")[0])
            header = ["GitHub", "Discord\u306eID"]
            values = (
                [header]
                if cells.endswith("A1:B1")
                else [[header[0]], ["alice"], ["blocked-user"]]
                if "!A1:A3" in cells
                else [[header[1]], [self.user], [self.blocked]]
            )
            result = {"range": cells, "values": values}
            if self.fault == "sheet_bad_headers" and cells.endswith("A1:B1"):
                result["values"] = [["GitHub", "GitHub"]]
        else:
            raise AssertionError("Unexpected fake API endpoint")
        return Response(json.dumps(result).encode())

    def arrange(self):
        settings = self.worker.Settings.from_mapping(
            {
                "GITHUB_READ_TOKEN": "fake",
                "DISCORD_BOT_TOKEN": "fake",
                "PROJECTS_DB": str(self.state / "projects.sqlite3"),
                "WEEKLY_LEDGER_DB": str(self.state / "weekly.sqlite3"),
            }
        )
        transport = self.app.PinnedDiscord(
            "fake", self.app.APPLICATION, False, projects_channel=self.app.PROJECTS_CHANNEL
        )
        transport.verify_identity()
        base = self.worker.build_worker(
            settings,
            weekly_render=self.weekly_progress_core.render,
            weekly_ledger_type=self.weekly_progress_delivery.Ledger,
            discord_request=transport,
        )
        import projects_route

        projects_route.configure(base, self.config, self.worker, "fake", transport)
        sync = self.app.configure_sheet_sync(self.config, self.root)
        if sync:
            sync.tick()
        runtime = self.app.configure_mentions(
            base, self.config, self.root, "fake", transport, self.state
        )
        try:
            self.sheet_sync.prepare_activation_boundary(
                runtime, Clock.value, collect_sources=self.mention_adapter.collect_sources
            )
            self.unified_mentions.prepare_unified_boundary(runtime, Clock.value)
        finally:
            runtime.close()

    def run(self, actions, driver="e2e", initialize=True, arrange=True):
        with application(self.root, self.private / "bindings.json") as app:
            self.modules(app, initialize=initialize)
            import contextlib
            import urllib.request

            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    patch.dict(
                        self.sheet_sync.Synchronizer.__init__.__kwdefaults__,
                        {"monotonic": lambda: Clock.value.timestamp()},
                    )
                )
                stack.enter_context(patch.object(Path, "home", return_value=self.home))
                stack.enter_context(patch.object(urllib.request, "urlopen", side_effect=self.api))
                stack.enter_context(
                    patch.object(
                        urllib.request, "build_opener", return_value=SimpleNamespace(open=self.api)
                    )
                )
                for module in [app] + [
                    m
                    for m in list(sys.modules.values())
                    if getattr(m, "__file__", None)
                    and str(self.root) in str(m.__file__)
                    and hasattr(m, "datetime")
                ]:
                    stack.enter_context(patch.object(module, "datetime", Clock))
                if arrange:
                    self.arrange()
                output = io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    if driver == "e2e":
                        code = 0
                    else:
                        code = self.integration(actions)
                self.output = output.getvalue()
                self.exit = code
        if driver == "e2e":
            return self.launch(actions)
        return code

    def launch(self, actions=(), verify=False, config_path=None):
        import contextlib
        import importlib.util
        import urllib.request

        spec = importlib.util.spec_from_file_location(
            "production_launch_fixture", self.root / "runtime/launch.py"
        )
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            if self.presence_enabled:
                sys.path.insert(0, str(self.root / "runtime/vendor"))
                import websocket

                stack.enter_context(
                    patch.object(
                        websocket,
                        "create_connection",
                        side_effect=lambda *a, **kw: GatewaySocket(self),
                    )
                )
            stack.enter_context(patch.object(Path, "home", return_value=self.home))
            stack.enter_context(patch.object(urllib.request, "urlopen", side_effect=self.api))
            stack.enter_context(
                patch.object(
                    urllib.request, "build_opener", return_value=SimpleNamespace(open=self.api)
                )
            )

            def loader(source):
                import importlib

                app = importlib.import_module("entrypoint")
                modules = app.load_modules(source)
                self.modules(app, initialize=False, config_path=config_path)
                stack.enter_context(
                    patch.dict(
                        self.sheet_sync.Synchronizer.__init__.__kwdefaults__,
                        {"monotonic": lambda: Clock.value.timestamp()},
                    )
                )
                for module in list(sys.modules.values()):
                    if (
                        getattr(module, "__file__", None)
                        and str(self.root) in str(module.__file__)
                        and hasattr(module, "datetime")
                    ):
                        stack.enter_context(patch.object(module, "datetime", Clock))
                return modules

            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):

                def urgent_setup(*args, **kwargs):
                    return self.app.configure_urgent(
                        *args,
                        **kwargs,
                        creation_source=self.creation_source,
                        clock=lambda: Clock.value,
                    )

                code = launcher.main(
                    [
                        "--private-bindings",
                        str(self.private / "bindings.json"),
                        "--release-root",
                        str(self.root),
                        "--config",
                        str(config_path or self.private / "config.json"),
                        "--verify-connection" if verify else "--run",
                    ],
                    loader=loader,
                    env={"GITHUB_READ_TOKEN": "fake", "DISCORD_BOT_TOKEN": "fake"},
                    stop=Stop(self, list(actions)),
                    install_signals=False,
                    urgent_setup=urgent_setup,
                )
        self.output = output.getvalue()
        self.exit = code
        return code

    def integration(self, actions):
        # Integration driver composes real components; E2E uses the full CLI main.
        settings = self.worker.Settings.from_mapping(
            {
                "GITHUB_READ_TOKEN": "fake",
                "DISCORD_BOT_TOKEN": "fake",
                "PROJECTS_DB": str(self.state / "projects.sqlite3"),
                "WEEKLY_LEDGER_DB": str(self.state / "weekly.sqlite3"),
            }
        )
        transport = self.app.PinnedDiscord(
            "fake", self.app.APPLICATION, True, projects_channel=self.app.PROJECTS_CHANNEL
        )
        transport.verify_identity()
        base = self.worker.build_worker(
            settings,
            weekly_render=self.weekly_progress_core.render,
            weekly_ledger_type=self.weekly_progress_delivery.Ledger,
            discord_request=transport,
        )
        import projects_route
        import deadline_runtime

        projects_route.configure(base, self.config, self.worker, "fake", transport)
        self.app.configure_weekly(base, self.config, self.root)
        runtime = self.app.configure_mentions(
            base, self.config, self.root, "fake", transport, self.state
        )
        guarded = self.sheet_sync.ActivationGuard(runtime)
        sync = self.app.configure_sheet_sync(self.config, self.root)
        composed = self.sheet_sync.SyncedWorker(guarded, sync) if sync else guarded
        composed = deadline_runtime.configure(
            composed, self.config, transport, self.state, self.root, self.worker, "fake"
        )
        composed = self.app.configure_urgent(
            composed, self.config, transport, self.state, self.root, self.worker, "fake"
        )
        try:
            print(json.dumps(composed.tick(Clock.value)))
            for action in actions:
                Clock.value += timedelta(seconds=300)
                action(self)
                print(json.dumps(composed.tick(Clock.value)))
            return 0
        finally:
            composed.close()


class GatewaySocket:
    """WebSocket boundary only; real GatewayPresence owns session and threads."""

    def __init__(self, world):
        self.world = world
        world.gateway_connections += 1
        self.packets = [(1, json.dumps({"op": 10, "d": {"heartbeat_interval": 1000}}).encode())]
        self.closed = False

    def getstatus(self):
        return 101

    def settimeout(self, value):
        pass

    def send(self, text):
        packet = json.loads(text)
        op = packet["op"]
        if op in (2, 6):
            if self.world.gateway_mode == "fatal":
                self.packets.append((8, b"\x0f\xa4"))  # 4004
                self.world.gateway_finished.set()
            else:
                ready = {
                    "op": 0,
                    "s": 1,
                    "t": "READY" if op == 2 else "RESUMED",
                    "d": {
                        "user": {"id": self.world.app.APPLICATION, "bot": True},
                        "application": {"id": self.world.app.APPLICATION},
                        "session_id": "fake-session",
                        "resume_gateway_url": "wss://gateway.discord.gg",
                    },
                }
                self.packets.append((1, json.dumps(ready).encode()))
        elif op == 1:
            self.packets.append((1, b'{"op":11}'))
        elif op == 3:
            self.packets.extend([(1, b'{"op":1}'), (1, b'{"op":11}')])
            self.world.gateway_finished.set()

    def recv_data(self, **kwargs):
        if self.packets:
            return self.packets.pop(0)
        time.sleep(0.01)
        raise TimeoutError()

    def close(self, **kwargs):
        self.closed = True
