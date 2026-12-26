"""Independent category measurement over the same complete first-party app.

Only test code and unmodified third-party vendor code are omitted. No category
borrows another category's data. Child Python processes are measured at startup.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def call(args, env, fatal=True):
    result = subprocess.run([sys.executable, *args], cwd=ROOT, env=env)
    if fatal and result.returncode:
        raise SystemExit(result.returncode)
    return result.returncode


def main(category):
    env = dict(
        os.environ,
        COVERAGE_FILE=str(ROOT / (".coverage." + category)),
        COVERAGE_RCFILE=str(ROOT / ".coveragerc"),
        PYTHONPATH=os.pathsep.join(
            str(ROOT / p) for p in ("", "runtime", "deploy", "task/projects-change-bot", "task-2")
        ),
        DCON_TEST_SOURCE_ROOT=str(ROOT),
        PYTHONDONTWRITEBYTECODE="1",
    )
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_READ_TOKEN", "DISCORD_BOT_TOKEN"):
        env.pop(key, None)
    call(["-m", "coverage", "erase"], env)
    commands = []
    if category == "unit":
        commands.append(["run_tests.py"])
    commands.append(
        ["-m", "unittest", "discover", "-s", "tests/" + category, "-p", "test_*.py", "-q"]
    )
    failed = False
    for command in commands:
        failed = bool(call(["-m", "coverage", "run", *command], env, fatal=False)) or failed
    call(["-m", "coverage", "combine", "--keep"], env)
    call(["-m", "coverage", "json", "-o", "coverage-" + category + ".json"], env)
    call(["-m", "coverage", "xml", "-o", "coverage-" + category + ".xml"], env)
    data = json.loads((ROOT / ("coverage-" + category + ".json")).read_text())
    totals = data["totals"]
    percent = 100 * totals["covered_lines"] / totals["num_statements"]
    print(
        json.dumps(
            {
                "category": category,
                "line_coverage": percent,
                "statements": totals["num_statements"],
                "covered_lines": totals["covered_lines"],
                "branch_coverage": 100
                * totals.get("covered_branches", 0)
                / max(1, totals.get("num_branches", 0)),
                "minimum_line_coverage": 80,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    if failed:
        raise SystemExit("Category tests failed; measured report retained for diagnosis")
    if percent < 80:
        raise SystemExit("Independent category line coverage below 80%")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("category", choices=["unit", "integration", "e2e"])
    main(parser.parse_args().category)
