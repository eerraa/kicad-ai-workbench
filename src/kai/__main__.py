"""Run as a module or directly from a release's isolated launcher."""
import sys
from pathlib import Path

if not __package__:
    # -I omits both cwd and the script directory. Select this release ahead of
    # stale editable package paths that may still be present in the interpreter.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kai.cli import main

if __name__ == "__main__":
    sys.exit(main())
