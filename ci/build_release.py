"""Build deterministic public-safe releases; all production values stay on VM."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import zipfile
from ci.manifests import ROOT, canonical, regenerate


def build(root, destination, commit):
    root = Path(root).resolve()
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("Exact Git commit required")
    source = json.loads((root / "MANIFEST.sha256.json").read_text())
    runtime = json.loads((root / "runtime/MANIFEST.sha256.json").read_text())
    paths = {root / name for name in source} | {root / "runtime" / name for name in runtime}
    paths |= {root / "MANIFEST.sha256.json", root / "runtime/MANIFEST.sha256.json"}
    for base in (root / "deploy", root / "ci"):
        paths |= {
            p
            for p in base.rglob("*")
            if p.is_file() and p.suffix in (".py", ".in", ".md") and "__pycache__" not in p.parts
        }
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(paths)}
    manifest = {
        "schema_version": 1,
        "commit": commit,
        "source_revision": hashlib.sha256(canonical(source)).hexdigest(),
        "runtime_revision": hashlib.sha256(canonical(runtime)).hexdigest(),
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }
    files["RELEASE-MANIFEST.json"] = (
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    ).encode()
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w") as bundle:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            bundle.writestr(info, data)
    return {
        "commit": commit,
        "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
        "source_revision": manifest["source_revision"],
        "runtime_revision": manifest["runtime_revision"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", default="dist/projects-notifications.zip")
    args = parser.parse_args()
    regenerate(check=True)
    print(json.dumps(build(ROOT, args.output, args.commit), sort_keys=True))
