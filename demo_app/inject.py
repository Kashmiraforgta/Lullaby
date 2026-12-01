"""Fault injector CLI.

  python -m demo_app.inject list
  python -m demo_app.inject status
  python -m demo_app.inject bad_deploy     # or any mode from `list`; use `none` to clear
"""
from __future__ import annotations

import sys

from demo_app import failures
from oncall.config import get_settings


def main(argv: list[str]) -> int:
    settings = get_settings()
    if len(argv) != 1 or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == "list":
        print("\n".join(failures.MODES))
    elif cmd == "status":
        print(failures.get_mode(settings))
    else:
        try:
            failures.inject(settings, cmd)
        except ValueError as exc:
            print(exc)
            return 2
        print(f"failure mode is now: {cmd}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
