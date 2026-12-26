import argparse
import json
import sys
from datetime import datetime, timezone
from .core import latest_due, render, timestamp

parser = argparse.ArgumentParser(description="Render only; never sends externally")
parser.add_argument("history")
parser.add_argument("--slot", help="Wednesday 12:00 JST with offset; defaults to latest due slot")
args = parser.parse_args()
with open(args.history, encoding="utf-8") as source:
    history = json.load(source)
summary = render(
    history, timestamp(args.slot) if args.slot else latest_due(datetime.now(timezone.utc))
)
sys.stdout.reconfigure(encoding="utf-8")
print(summary.content)
