"""Reject secret material and private operational files in the public tree."""

import re
from pathlib import Path
import subprocess

PATTERNS = [
    rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    rb"gh[pousr]_[A-Za-z0-9]{20,}",
    rb"github_pat_[A-Za-z0-9_]{20,}",
    rb"AIza[A-Za-z0-9_-]{30,}",
    rb"C:[/\\]Users[/\\][^\s'\"]+",
]


def scan(root):
    root = Path(root)
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode().split("\0")
    findings = []
    for name in filter(None, names):
        path = root / name
        if (
            path.suffix in (".pem", ".key", ".pfx", ".sqlite3", ".db", ".env")
            or path.name == "production-bindings.json"
        ):
            findings.append(name)
        data = path.read_bytes()
        if any(re.search(pattern, data) for pattern in PATTERNS):
            findings.append(name)
    if findings:
        raise ValueError(
            "Public scan failed (contents suppressed): " + ", ".join(sorted(set(findings)))
        )
    print("Public source scan passed")


if __name__ == "__main__":
    scan(Path(__file__).resolve().parents[1])
