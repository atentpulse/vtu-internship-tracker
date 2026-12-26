"""Module entrypoint for `python -m vtu_tracker`."""

import sys

from vtu_tracker.monitor import main

if __name__ == "__main__":
    sys.exit(main())
