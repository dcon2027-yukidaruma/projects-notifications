"""Public verified-main release puller; no inbound VM listener or GitHub secret.

The existing service user runs this after the one-time private bootstrap. A
verified GitHub-hosted build attestation is mandatory before executing its code.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import urllib.request
from deploy.release import Blocked, Deployment, Host, atomic, extract, read, require


def get(url):
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "ProjectsReleasePuller/1"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(100_000_001)
    require(len(data) <= 100_000_000, "download_limit")
    return data


def latest(repository, fetch=get, current=None):
    require(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository), "invalid_repository")
    api = "https://api.github.com/repos/" + repository
    branch = json.loads(fetch(api + "/commits/main"))
    commit = branch["sha"]
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "invalid_main_commit")
    if commit == current:
        return commit, {}
    runs = json.loads(
        fetch(
            api + "/actions/workflows/ci.yml/runs?event=push&head_sha=" + commit + "&per_page=100"
        )
    )
    successful = [
        r
        for r in runs["workflow_runs"]
        if r["head_sha"] == commit
        and r["head_branch"] == "main"
        and r["event"] == "push"
        and r["status"] == "completed"
        and r["conclusion"] == "success"
    ]
    require(successful, "main_ci_not_verified")
    release = json.loads(fetch(api + "/releases/tags/deploy-" + commit))
    require(not release["draft"] and not release["prerelease"], "release_not_final")
    assets = {a["name"]: a for a in release["assets"]}
    require(
        "projects-notifications.zip" in assets and "provenance.jsonl" in assets,
        "release_assets_missing",
    )
    return commit, assets


def sync(repository, host=None, fetch=get, execute=subprocess.run, activation=None):
    host = host or Host()
    deployment = Deployment(host)
    checkpoint = deployment.base / "deployed.json"
    current = read(checkpoint) if checkpoint.exists() else {}
    require(not current.get("paused"), "deployment_paused_after_rollback")
    if current.get("live") is not None:
        require(deployment.snapshot() == current["live"], "unmanaged_live_change")
    commit, assets = latest(repository, fetch, current.get("commit"))
    if current.get("commit") == commit:
        return {"status": "already_current", "commit": commit}
    failed = deployment.base / "failed-release.json"
    require(
        not failed.exists() or read(failed)["commit"] != commit,
        "failed_release_requires_operator_review",
    )
    cache = deployment.base / "release-cache"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = cache / (commit + ".zip")
    provenance = cache / (commit + ".jsonl")
    for path, name in ((archive, "projects-notifications.zip"), (provenance, "provenance.jsonl")):
        url = assets[name]["browser_download_url"]
        require(
            url.startswith(
                "https://github.com/" + repository + "/releases/download/deploy-" + commit + "/"
            ),
            "asset_origin_mismatch",
        )
        atomic(path, fetch(url))
    result = execute(
        [
            "gh",
            "attestation",
            "verify",
            str(archive),
            "--bundle",
            str(provenance),
            "--repo",
            repository,
            "--signer-workflow",
            repository + "/.github/workflows/ci.yml",
            "--source-ref",
            "refs/heads/main",
            "--source-digest",
            commit,
            "--deny-self-hosted-runners",
        ],
        capture_output=True,
        timeout=90,
    )
    require(result.returncode == 0, "github_build_attestation_unverified")
    release, manifest = extract(
        archive, deployment.base / "git-releases", hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    require(manifest["commit"] == commit, "attested_source_commit_mismatch")
    try:
        receipt, operation = deployment.deploy(release, activation)
        return {"status": receipt["state"], "commit": commit, "operation": str(operation)}
    except Exception:
        atomic(failed, json.dumps({"commit": commit, "status": "held_for_review"}).encode())
        raise


def main(argv=None, **injections):
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument(
        "--activation-profile",
        help="Existing private native-Priority config for first activation only",
    )
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        activation = read(args.activation_profile) if args.activation_profile else None
        print(
            json.dumps(sync(args.repository, activation=activation, **injections), sort_keys=True)
        )
        return 0
    except Exception as error:
        print(
            json.dumps(
                {
                    "status": "held",
                    "reason": str(error) if isinstance(error, Blocked) else type(error).__name__,
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
