"""Messages for the person running the scan. They go to stderr, so reports stay clean."""

import sys


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)
