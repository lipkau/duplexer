"""The container's health check: healthy while the watcher keeps touching its heartbeat file.

The image runs it as `python -m duplexer.healthcheck`. It uses only the standard library, so it
starts well within the check's timeout.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HEARTBEAT_FILE = Path("/tmp/duplexer.alive")

# The watch loop touches the file every second. The slack covers a pass that runs late, such as
# the startup check processing a file on the main thread.
MAX_HEARTBEAT_AGE_SECONDS = 30.0


def heartbeat_is_fresh(
    heartbeat_file: Path = HEARTBEAT_FILE, max_age: float = MAX_HEARTBEAT_AGE_SECONDS
) -> bool:
    """Return True if the heartbeat file exists and was touched within `max_age` seconds."""
    try:
        touched = heartbeat_file.stat().st_mtime
    except OSError:
        return False
    return time.time() - touched <= max_age


if __name__ == "__main__":
    sys.exit(0 if heartbeat_is_fresh() else 1)
