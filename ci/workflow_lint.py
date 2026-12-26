"""Repository policy and syntax checks for public, isolated GitHub-hosted CI."""

from pathlib import Path
import re
import yaml


def check(path):
    text = Path(path).read_text(encoding="utf-8")
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    if workflow.get("permissions") != {"contents": "read"}:
        raise ValueError("Default workflow token must be read-only")
    events = workflow["on"]
    if "pull_request" not in events or "pull_request_target" in events or "workflow_run" in events:
        raise ValueError("Untrusted PR execution must remain isolated")
    if events.get("push", {}).get("branches") != ["main"]:
        raise ValueError("Main-only push release source required")
    for name, job in workflow["jobs"].items():
        if job.get("runs-on") != "ubuntu-24.04":
            raise ValueError("Only GitHub-hosted runners are allowed")
        if name != "release" and "permissions" in job:
            raise ValueError("PR jobs cannot elevate token permissions")
        if (
            name == "release"
            and job.get("if") != "github.event_name == 'push' && github.ref == 'refs/heads/main'"
        ):
            raise ValueError("Release must be limited to a trusted main push")
        for step in job["steps"]:
            if "uses" in step and not re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[a-f0-9]{40}", step["uses"]
            ):
                raise ValueError("Actions require full immutable commit pins")
    categories = workflow["jobs"]["tests"]["strategy"]["matrix"]["category"]
    if categories != ["unit", "integration", "e2e"]:
        raise ValueError("Independent categories are mandatory")
    if (
        "secrets." in text
        or "\t" in text
        or any(line.rstrip() != line for line in text.splitlines())
    ):
        raise ValueError("Workflow contains a secret reference or invalid whitespace")
    print("Workflow syntax and isolation policy passed")


if __name__ == "__main__":
    check(Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml")
