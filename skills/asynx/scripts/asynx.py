#!/usr/bin/env python3
"""Run the bundled runtime; never install packages or fetch code implicitly."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from asxlib.entrypoint import main

if __name__ == "__main__":
    main()
