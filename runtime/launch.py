"""Production entry point: immutable release plus private VM-only binding file."""

import argparse
import json
from pathlib import Path
import sys
from private_bindings import application


def main(argv=None, **injections):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--private-bindings", required=True)
    parser.add_argument("--release-root", default=str(Path(__file__).resolve().parents[1]))
    options, remaining = parser.parse_known_args(argv)
    try:
        with application(options.release_root, options.private_bindings) as app:
            return app.main(
                remaining + ["--source-root", str(Path(options.release_root).resolve())],
                **injections,
            )
    except Exception:
        print(json.dumps({"status": "blocked", "reason": "private_release_configuration_invalid"}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
