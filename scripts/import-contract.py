#!/usr/bin/env python3
"""Import a versioned gateway release directory; no network or latest lookup."""
from pathlib import Path
import argparse
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/asynx/runtime"))
from asxlib.contracts import command_reference, import_contract


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="directory containing manifest.json, openapi.json and client-contract.json")
    args = parser.parse_args()
    try:
        result = import_contract(args.source)
        (ROOT / "skills/asynx/references/task-contract.md").write_text(command_reference(), encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Contract import rejected: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
