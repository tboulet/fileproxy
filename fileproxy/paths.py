"""
Path management for fileproxy.

Determines the base directory for request/response files.

Resolution order:
    1. Explicit `base_dir` argument (if passed to server/client)
    2. FILEPROXY_DIR environment variable
    3. /tmp/fileproxy-{username}/
"""

import getpass
import os
from pathlib import Path


def get_base_dir(base_dir: str = None) -> Path:
    """Resolve the base directory for fileproxy data.

    Args:
        base_dir: Explicit override. If provided, used directly.

    Returns:
        Absolute Path to the base directory.
    """
    if base_dir is not None:
        return Path(base_dir).resolve()

    env_dir = os.environ.get("FILEPROXY_DIR")
    if env_dir:
        return Path(env_dir).resolve()

    username = getpass.getuser()
    return Path(f"/tmp/fileproxy-{username}")


def get_func_input_dir(base_dir: Path, func_name: str) -> Path:
    """Get the input directory for a specific function."""
    return base_dir / func_name / "input"


def get_func_output_dir(base_dir: Path, func_name: str) -> Path:
    """Get the output directory for a specific function."""
    return base_dir / func_name / "output"


def get_heartbeat_file(base_dir: Path) -> Path:
    """Get the path to the server heartbeat file."""
    return base_dir / "server_heartbeat.json"


def get_stop_file(base_dir: Path) -> Path:
    """Get the path to the stop sentinel file."""
    return base_dir / "_stop_server"
