#!/usr/bin/env python3
"""Export the installed command definitions without loading credentials or making requests."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/asynx/runtime"))

from asxlib.cli import parser
from asxlib.contracts import contract_status


def commands(command: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> list[dict]:
    # Fix formatting independently of the exporting terminal's COLUMNS setting.
    command.formatter_class = lambda prog: argparse.HelpFormatter(prog, width=100)
    result = [{"path": list(path), "help": command.format_help()}]
    for action in command._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                result.extend(commands(child, (*path, name)))
    return result


def export() -> dict:
    status = contract_status()
    source = ROOT / "skills/asynx/runtime/asxlib"
    return {
        "schema_version": 1,
        "runtime_version": status["runtime_version"],
        "contract_api_version": status["contract_api_version"],
        "help_language": "zh-CN",
        "source_sha256": {name: hashlib.sha256((source / name).read_bytes()).hexdigest()
                          for name in ("cli.py", "constants.py", "models3d.py")},
        "commands": commands(parser(prog="asynx")),
    }


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("output", type=Path, help="Destination JSON snapshot (explicit export only)")
    destination = args.parse_args().output
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(export(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
