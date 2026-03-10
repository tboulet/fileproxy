"""
Status checking for fileproxy servers.

Allows clients to verify whether a server is running and inspect its state.
"""

import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fileproxy.paths import get_base_dir, get_heartbeat_file


def status(*, base_dir: Optional[str] = None) -> Dict[str, Any]:
    """Check the status of the fileproxy server.

    Reads the heartbeat file and returns server information.

    Args:
        base_dir: Override for the data directory. Defaults to
                  FILEPROXY_DIR env var or /tmp/fileproxy-{user}/.

    Returns:
        Dictionary with keys:
            - alive (bool): True if server heartbeat is recent (< 30s)
            - pid (int or None): Server process ID
            - functions (list[str] or None): Registered function names
            - started_at (str or None): Server start time (ISO format)
            - last_update (str or None): Last heartbeat time (ISO format)
            - age (float or None): Seconds since last heartbeat
            - requests_processed (int or None): Total requests processed
            - currently_processing (str or None): Current request being processed
            - base_dir (str): Resolved base directory path
    """
    resolved_base_dir = get_base_dir(base_dir)
    heartbeat_file = get_heartbeat_file(resolved_base_dir)

    result = {
        "alive": False,
        "pid": None,
        "functions": None,
        "started_at": None,
        "last_update": None,
        "age": None,
        "requests_processed": None,
        "currently_processing": None,
        "base_dir": str(resolved_base_dir),
    }

    if not heartbeat_file.exists():
        return result

    try:
        with open(heartbeat_file, "r") as f:
            heartbeat = json.load(f)

        last_epoch = heartbeat.get("last_update_epoch", 0)
        age = time.time() - last_epoch

        result["pid"] = heartbeat.get("pid")
        result["functions"] = heartbeat.get("functions")
        result["started_at"] = heartbeat.get("started_at")
        result["last_update"] = heartbeat.get("last_update")
        result["age"] = round(age, 1)
        result["requests_processed"] = heartbeat.get("requests_processed")
        result["currently_processing"] = heartbeat.get("currently_processing")
        result["alive"] = age < 30

    except (json.JSONDecodeError, OSError):
        pass

    return result
