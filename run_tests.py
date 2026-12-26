"""Offline component regression runner. No credential or network operations."""

import json
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parent
env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
for key in ("GITHUB_READ_TOKEN", "DISCORD_BOT_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
    env.pop(key, None)
env["PYTHONPATH"] = str(root / "task/projects-change-bot") + os.pathsep + str(root / "task-2")
env["DCON_TEST_SOURCE_ROOT"] = str(root)
env.pop("DCON_DEADLINE_CANDIDATE_ROOT", None)
results = []
for name, cwd, args in [
    ("core", root / "task/projects-change-bot", ["-m", "unittest", "discover", "-s", ".", "-q"]),
    ("weekly", root / "task-2", ["-m", "unittest", "discover", "-s", "tests", "-q"]),
    ("runtime", root / "runtime", ["-m", "unittest", "discover", "-s", ".", "-q"]),
    (
        "deployment",
        root,
        ["-m", "unittest", "discover", "-s", "deploy", "-p", "test_urgent_deploy.py", "-q"],
    ),
    (
        "offline",
        root / "runtime",
        ["entrypoint.py", "--config", "config.example.json", "--source-root", str(root), "--check"],
    ),
]:
    result = subprocess.run(
        [sys.executable, "-B"] + args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    record = {
        "suite": name,
        "exit": result.returncode,
        "output": (result.stdout + result.stderr)[-8000:],
    }
    results.append(record)
    print(json.dumps(record), flush=True)
raise SystemExit(any(record["exit"] for record in results))
