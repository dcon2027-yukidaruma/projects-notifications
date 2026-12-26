"""Fixed-source, read-only Sheets synchronization; no discovery or secret logging."""

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

ACCOUNT = "sheet-reader@example-project.iam.gserviceaccount.com"
SHEET = "EXAMPLE_PRIVATE_SHEET"
SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://sheets.googleapis.com/v4/spreadsheets/" + SHEET
CERT_SHA256 = "0000000000000000000000000000000000000000000000000000000000000000"


class SyncHeld(Exception):
    pass


class SnapshotDurabilityUncertain(Exception):
    def __init__(self, present):
        self.present = present
        super().__init__("snapshot_replaced_durability_uncertain")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(url, *, data=None, token=None):
    if not (
        url == TOKEN_URL
        and data is not None
        and token is None
        or url.startswith(API + "?")
        and data is None
        and token
        or url.startswith(API + "/values/")
        and data is None
        and token
    ):
        raise SyncHeld("endpoint_not_allowed")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
            raw = response.read(131073)
        if len(raw) > 131072:
            raise ValueError()
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except Exception:
        raise SyncHeld("google_read_failed") from None


def private_file(path, limit=16384):
    path = Path(path)
    if (
        not hasattr(os, "getuid")
        or path.is_symlink()
        or path.resolve(strict=True) != path.absolute()
        or path.parent.stat().st_uid != os.getuid()
        or stat.S_IMODE(path.parent.stat().st_mode) != 0o700
    ):
        raise SyncHeld("private_file_invalid")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        st = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o600
            or st.st_size > limit
        ):
            raise SyncHeld("private_file_invalid")
        return stream.read(limit + 1)


def openssl(args, data=None):
    try:
        result = subprocess.run(
            ["openssl"] + args,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=True,
        )
        return result.stdout
    except Exception:
        raise SyncHeld("key_operation_failed") from None


def validate_key(directory):
    key, cert = directory / "private-key.pem", directory / "public-certificate.pem"
    private_file(key)  # Validate owner/mode/no-symlink; never return or print key contents.
    public = private_file(cert)
    try:
        if b"PRIVATE KEY" in public:
            raise ValueError()
        der = ssl.PEM_cert_to_DER_cert(public.decode("ascii"))
        if hashlib.sha256(der).hexdigest() != CERT_SHA256:
            raise ValueError()
        openssl(["x509", "-in", str(cert), "-checkend", "0", "-noout"])
        a = openssl(["pkey", "-in", str(key), "-pubout", "-outform", "DER"])
        pem = openssl(["x509", "-in", str(cert), "-pubkey", "-noout"])
        b = openssl(["pkey", "-pubin", "-outform", "DER"], pem)
        if a != b:
            raise ValueError()
    except Exception:
        raise SyncHeld("certificate_or_key_invalid") from None
    return key


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class SheetReader:
    def __init__(
        self,
        key_id,
        key,
        *,
        request=request_json,
        signer=None,
        clock=lambda: datetime.now(timezone.utc),
    ):
        if not isinstance(key_id, str) or not re.fullmatch("[a-f0-9]{40}", key_id):
            raise SyncHeld("unverified_key_id")
        self.key_id, self.key, self.request, self.clock = key_id, key, request, clock
        self.signer = signer or (lambda data: openssl(["dgst", "-sha256", "-sign", str(key)], data))
        self._token = None
        self._expires = 0

    def token(self):
        now = int(self.clock().timestamp())
        if self._token is not None and now + 60 < self._expires:
            return self._token

        def enc(value):
            return b64(json.dumps(value, separators=(",", ":")).encode())

        head = enc({"alg": "RS256", "typ": "JWT", "kid": self.key_id})
        claims = enc(
            {"iss": ACCOUNT, "scope": SCOPE, "aud": TOKEN_URL, "iat": now, "exp": now + 3600}
        )
        body = (head + "." + claims).encode("ascii")
        assertion = body.decode("ascii") + "." + b64(self.signer(body))
        result = self.request(
            TOKEN_URL,
            data=urllib.parse.urlencode(
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                }
            ).encode("ascii"),
        )
        token, expiry = result.get("access_token"), result.get("expires_in")
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 16384
            or result.get("token_type", "").lower() != "bearer"
            or type(expiry) is not int
            or not 1 <= expiry <= 3600
        ):
            raise SyncHeld("token_response_invalid")
        self._token, self._expires = token, now + expiry
        return token

    def metadata(self):
        fields = "spreadsheetId,sheets(properties(sheetId,title,hidden,gridProperties(rowCount,columnCount)))"
        return self.request(
            API + "?" + urllib.parse.urlencode({"fields": fields}), token=self.token()
        )

    def range(self, sheet, cells):
        if sheet != "Sheet1" or not re.fullmatch(r"[A-Z]{1,2}1:[A-Z]{1,2}[1-9][0-9]{0,3}", cells):
            raise SyncHeld("range_not_allowed")
        return self.request(
            API
            + "/values/"
            + urllib.parse.quote(sheet + "!" + cells, safe="")
            + "?"
            + urllib.parse.urlencode(
                {"valueRenderOption": "FORMATTED_VALUE", "fields": "range,values"}
            ),
            token=self.token(),
        )


def atomic_snapshot(path, payload):
    path = Path(path)
    parent = path.parent
    if (
        not hasattr(os, "getuid")
        or parent.is_symlink()
        or parent.resolve(strict=True) != parent.absolute()
        or parent.stat().st_uid != os.getuid()
        or stat.S_IMODE(parent.stat().st_mode) != 0o700
    ):
        raise SyncHeld("snapshot_directory_invalid")
    if path.exists() or path.is_symlink():
        private_file(path, 65536)
    temp = None
    try:
        fd, temp = tempfile.mkstemp(prefix=".sheet-snapshot-", dir=parent)
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        temp = None
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except Exception:
            # Replacement has happened. Do not pretend the old snapshot remains
            # or attempt a destructive rollback; reconcile the visible bytes.
            try:
                present = private_file(path, 65536) == payload
            except Exception:
                present = False
            raise SnapshotDurabilityUncertain(present) from None
    finally:
        if temp is not None:
            os.unlink(temp)


class Synchronizer:
    def __init__(
        self,
        reader,
        provider,
        snapshot,
        *,
        clock=lambda: datetime.now(timezone.utc),
        monotonic=time.monotonic,
        writer=atomic_snapshot,
    ):
        self.reader, self.provider, self.snapshot = reader, provider, snapshot
        self.clock, self.monotonic, self.writer = clock, monotonic, writer
        self.next_due = 0

    def tick(self):
        if self.monotonic() < self.next_due:
            return {"status": "not_due"}
        # Wait five minutes after completion, including failed reads; no retry storm.
        try:
            artifact = self.provider.capture_snapshot(
                self.reader.metadata, self.reader.range, clock=self.clock
            )
            self.provider.verify_snapshot(artifact.payload, artifact.sha256, self.clock())
            self.writer(self.snapshot, artifact.payload)
            return {
                "status": "updated",
                "loaded_at": json.loads(artifact.payload)["loaded_at"],
                "sha256": artifact.sha256,
            }
        except SnapshotDurabilityUncertain as error:
            return {
                "status": "durability_uncertain",
                "replacement_present": error.present,
                "loaded_at": json.loads(artifact.payload)["loaded_at"] if error.present else None,
                "sha256": artifact.sha256 if error.present else None,
            }
        except Exception:
            # Never include exception text, Google response bodies, assertions or tokens.
            return {"status": "held"}
        finally:
            self.next_due = self.monotonic() + 300


class SyncedWorker:
    def __init__(self, worker, sync, *, clock=lambda: datetime.now(timezone.utc)):
        self.worker, self.sync = worker, sync
        self.clock = clock

    def tick(self, now, **kwargs):
        sync_result = self.sync.tick()
        # The outer loop captured now before network I/O; use the actual post-read
        # time so a freshly loaded mapping is never treated as future-dated.
        result = self.worker.tick(self.clock(), **kwargs)
        result["sheet_sync"] = sync_result
        return result

    def close(self):
        self.worker.close()


def create_activation_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mention_activation_boundary(
        id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
        project_id TEXT NOT NULL, observed_at TEXT NOT NULL,
        project_seq INTEGER NOT NULL, docs_sha256 TEXT NOT NULL, outbox_seq INTEGER NOT NULL)""")


def activation_boundary_valid(runtime, now):
    """Validate durable completion, not merely mentions.enabled=true.

    Mutable baselines/cursors may advance normally. The immutable initial boundary
    and preactivation outbox high-water must remain consistent with those values.
    """
    try:
        db = runtime.journal.db
        rows = db.execute(
            "SELECT id,version,project_id,observed_at,project_seq,docs_sha256,outbox_seq FROM mention_activation_boundary"
        ).fetchall()
        if len(rows) != 1:
            return False
        ident, version, project, observed, seq, digest, outbox = tuple(rows[0])
        when = datetime.fromisoformat(observed)
        if (
            ident != 1
            or version != 1
            or project != "EXAMPLE_NODE_5"
            or when.tzinfo is None
            or now.tzinfo is None
            or when > now
            or type(seq) is not int
            or seq < 0
            or type(outbox) is not int
            or outbox < 0
            or not isinstance(digest, str)
            or not re.fullmatch("[a-f0-9]{64}", digest)
        ):
            return False
        high = runtime.worker.journal.db.execute(
            "SELECT COALESCE(MAX(seq),0) FROM events"
        ).fetchone()[0]
        baseline = json.loads(
            runtime.worker.journal.db.execute(
                "SELECT snapshot FROM baseline WHERE id=1"
            ).fetchone()[0]
        )
        if baseline.get("project_id") != project:
            return False
        cursor = db.execute("SELECT project_seq FROM integration_cursor WHERE id=1").fetchone()[0]
        docs = db.execute("SELECT docs FROM mention_baseline WHERE id=1").fetchone()[0]
        meta = datetime.fromisoformat(
            db.execute("SELECT observed_at FROM mention_meta WHERE id=1").fetchone()[0]
        )
        if (
            not seq <= cursor <= high
            or meta.tzinfo is None
            or not when <= meta <= now
            or not isinstance(json.loads(docs), dict)
        ):
            return False
        if meta == when and hashlib.sha256(docs.encode()).hexdigest() != digest:
            verify_migration = getattr(runtime, "unified_baseline_digest_valid", None)
            if not callable(verify_migration) or not verify_migration(meta, docs):
                return False
        if db.execute(
            "SELECT 1 FROM mention_outbox WHERE state='pending' AND seq<=? LIMIT 1", (outbox,)
        ).fetchone():
            return False
        if db.execute("SELECT COALESCE(MAX(seq),0) FROM mention_outbox").fetchone()[0] < outbox:
            return False
        verify_unified = getattr(runtime, "unified_valid", None)
        return verify_unified(now) if callable(verify_unified) else True
    except Exception:
        return False


class ActivationGuard:
    def __init__(self, runtime, *, clock=lambda: datetime.now(timezone.utc)):
        self.runtime, self.clock = runtime, clock

    def tick(self, now, **kwargs):
        if not activation_boundary_valid(self.runtime, self.clock()):
            result = self.runtime.worker.tick(now, **kwargs)
            result["mentions"] = {"status": "held", "reason": "activation_boundary_unverified"}
            return result
        return self.runtime.tick(now, **kwargs)

    def prepare_baselines(self, now):
        if not activation_boundary_valid(self.runtime, self.clock()):
            return {"status": "held", "reason": "activation_boundary_unverified", "posts": 0}
        # A verified boundary requires existing baselines; never rebaseline on restart.
        return {"status": "verified_existing", "posts": 0}

    def close(self):
        self.runtime.close()


def prepare_activation_boundary(runtime, now, *, collect_sources):
    """Explicit one-time, nonposting activation under the existing service lock.

    Caller backs up private DBs/config first and keeps mentions disabled until this
    succeeds. Existing receipts are never deleted, reset or retried. A pending old
    delivery requires reconciliation and blocks activation rather than being sent.
    """
    if now.tzinfo is None:
        raise SyncHeld("activation_clock_invalid")
    db = runtime.journal.db
    create_activation_schema(db)
    if db.execute("SELECT 1 FROM mention_activation_boundary WHERE id=1").fetchone():
        if not activation_boundary_valid(runtime, now):
            raise SyncHeld("activation_boundary_inconsistent")
        return {"status": "already_prepared", "posts": 0}
    if db.execute("SELECT 1 FROM mention_outbox WHERE state='pending' LIMIT 1").fetchone():
        raise SyncHeld("old_pending_mentions_require_reconciliation")
    snapshot = runtime.worker.collector()
    if snapshot.get("project_id") != "EXAMPLE_NODE_5":
        raise SyncHeld("activation_project_mismatch")
    urls = [item["url"] for item in snapshot["items"].values() if item["kind"] == "Issue"]
    documents = collect_sources(urls, runtime.source_get)
    payload = json.dumps(documents, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode()).hexdigest()
    # This is a real stable observation, not a synthetic event. Normal Project
    # changes/weekly coverage retain their existing journal semantics.
    runtime.worker.journal.observe(snapshot, now.isoformat())
    high = runtime.worker.journal.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[
        0
    ]
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM mention_outbox WHERE state='pending' LIMIT 1").fetchone():
            raise SyncHeld("old_pending_mentions_require_reconciliation")
        db.execute("INSERT OR REPLACE INTO mention_baseline(id,docs) VALUES(1,?)", (payload,))
        db.execute(
            "INSERT OR REPLACE INTO mention_meta(id,observed_at) VALUES(1,?)", (now.isoformat(),)
        )
        db.execute("INSERT OR REPLACE INTO integration_cursor(id,project_seq) VALUES(1,?)", (high,))
        outbox = db.execute("SELECT COALESCE(MAX(seq),0) FROM mention_outbox").fetchone()[0]
        db.execute(
            "INSERT INTO mention_activation_boundary VALUES(1,1,?,?,?,?,?)",
            ("EXAMPLE_NODE_5", now.isoformat(), high, digest, outbox),
        )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return {"status": "prepared", "project_seq": high, "documents": len(documents), "posts": 0}
