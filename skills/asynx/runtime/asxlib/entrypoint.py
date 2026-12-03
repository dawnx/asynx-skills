"""One process entrypoint for the installed console command and bundled Skill."""
from __future__ import annotations

import io
import signal
import sys
from typing import NoReturn


def main() -> NoReturn:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")

    def stop(_signal: int, _frame: object) -> None:
        # Preserve the task's recovery information when a host stops the process.
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)

    from .dependencies import use_vendor_directory
    use_vendor_directory()
    from .cli import main as run
    run()
