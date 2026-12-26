"""Regenerate and verify the entire deployable source/runtime inventory."""

import argparse
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def write(path, value, check):
    data = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    if check:
        if path.read_bytes() != data:
            raise ValueError("Manifest stale: " + str(path.relative_to(ROOT)))
    else:
        path.write_bytes(data)


def inventory(root):
    return sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def regenerate(check=False):
    source_paths = []
    for directory in (ROOT / "task/projects-change-bot", ROOT / "task-2"):
        source_paths.extend(
            p
            for p in inventory(directory)
            if p.suffix == ".py" or "fixtures" in p.parts or p.name == "weekly.disabled.json"
        )
    source = {p.relative_to(ROOT).as_posix(): digest(p.read_bytes()) for p in source_paths}
    revision = digest(canonical(source))
    write(ROOT / "MANIFEST.sha256.json", source, check)
    entry = ROOT / "runtime/entrypoint.py"
    old = entry.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(?m)^REVISION = ["\'][0-9a-f]{64}["\']', 'REVISION = "' + revision + '"', old
    )
    if count != 1:
        raise ValueError("Entrypoint revision declaration invalid")
    if check and old != updated:
        raise ValueError("Entrypoint revision stale")
    if not check:
        entry.write_text(updated, encoding="utf-8", newline="\n")
    config_path = ROOT / "runtime/config.example.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if check and config["source_revision"] != revision:
        raise ValueError("Example revision stale")
    config["source_revision"] = revision
    write(config_path, config, check)
    runtime = {
        p.relative_to(ROOT / "runtime").as_posix(): digest(p.read_bytes())
        for p in inventory(ROOT / "runtime")
        if p.name != "MANIFEST.sha256.json"
    }
    write(ROOT / "runtime/MANIFEST.sha256.json", runtime, check)
    return {
        "source_revision": revision,
        "runtime_revision": digest(canonical(runtime)),
        "source_files": len(source),
        "runtime_files": len(runtime),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    print(json.dumps(regenerate(parser.parse_args().check), sort_keys=True))
