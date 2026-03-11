"""
FileProxy client — runs on compute nodes without internet.

Creates a proxy callable that serializes arguments to a file,
waits for the server to process them, and returns the result.

Usage:
    import fileproxy

    my_func = fileproxy.proxy("my_func")
    result = my_func(*args, **kwargs)
"""

import logging
import pickle
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fileproxy.exceptions import ServerNotRunningError, _ExceptionWrapper
from fileproxy.paths import get_base_dir, get_func_input_dir, get_func_output_dir

logger = logging.getLogger("fileproxy.client")

# Default timeout (seconds) waiting for the server to acknowledge the request
# (i.e., create the _started sentinel). This is short because the server
# polls frequently — if it's running, it will pick up the request quickly.
DEFAULT_NO_SERVER_TIMEOUT = 10.0


class FileProxyFunction:
    """A callable that routes function calls through the filesystem.

    Serializes (args, kwargs) to a request file, then polls for the
    response file written by the server.

    Timeout logic:
        - The client polls for both the _started sentinel and the response file
          on every iteration.
        - If neither appears within `no_server_timeout` seconds, the server is
          assumed to be down and ServerNotRunningError is raised.
        - Once the _started sentinel is detected, the timeout is disabled — the
          client waits indefinitely for the response (the function may be slow).
    """

    def __init__(
        self,
        func_name: str,
        *,
        base_dir: Optional[str] = None,
        no_server_timeout: float = DEFAULT_NO_SERVER_TIMEOUT,
        poll_interval: float = 0.1,
    ):
        """Initialize the proxy function.

        Args:
            func_name: Name of the function (must match server registration).
            base_dir: Override for the data directory. Defaults to
                      FILEPROXY_DIR env var or /tmp/fileproxy-{user}/.
            no_server_timeout: Seconds to wait for the server to acknowledge
                               the request (create _started file) before
                               raising ServerNotRunningError.
            poll_interval: Seconds between polling for the response file.
        """
        self.func_name = func_name
        self.base_dir = get_base_dir(base_dir)
        self.no_server_timeout = no_server_timeout
        self.poll_interval = poll_interval

        self.input_dir = get_func_input_dir(self.base_dir, func_name)
        self.output_dir = get_func_output_dir(self.base_dir, func_name)

        # Ensure directories exist (client may start before server)
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def __call__(self, *args, **kwargs):
        """Serialize the call, wait for server response, return result.

        Raises:
            ServerNotRunningError: If the server does not acknowledge within timeout.
            Exception: Re-raises any exception that occurred server-side.
        """
        # Create unique request filename
        req_id = uuid.uuid4().hex[:12]
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        filename = f"request_{req_id}_{timestamp}.pkl"

        req_file = self.input_dir / filename
        resp_file = self.output_dir / filename
        started_file = self.output_dir / f"request_{req_id}_{timestamp}_started"

        # Serialize request
        with open(req_file, "wb") as f:
            pickle.dump((args, kwargs), f)

        # Poll for response
        server_acknowledged = False
        time_waiting = 0.0

        while not resp_file.exists():
            time.sleep(self.poll_interval)
            time_waiting += self.poll_interval

            # Check for _started sentinel on every iteration
            if not server_acknowledged and started_file.exists():
                server_acknowledged = True
                logger.debug(
                    f"[{self.func_name}] Server acknowledged request, waiting for result..."
                )

            # Timeout only applies before server acknowledgement
            if not server_acknowledged and time_waiting >= self.no_server_timeout:
                req_file.unlink(missing_ok=True)
                raise ServerNotRunningError(
                    f"No response for '{self.func_name}' after "
                    f"{self.no_server_timeout}s — the server has not acknowledged "
                    f"the request. Is the fileproxy server running?\n"
                    f"Expected base_dir: {self.base_dir}"
                )

        # Load response
        with open(resp_file, "rb") as f:
            response = pickle.load(f)

        resp_file.unlink(missing_ok=True)

        # Re-raise server-side exceptions (wrapped for safe pickling)
        if isinstance(response, _ExceptionWrapper):
            exc = None
            if response.exception_bytes is not None:
                try:
                    exc = pickle.loads(response.exception_bytes)
                except Exception:
                    # __init__ signature mismatch, missing module, or other
                    # reconstruction failure — fall through to fallback
                    pass
            if exc is not None:
                raise exc
            # Fallback: original exception can't be reconstructed
            raise RuntimeError(
                f"Server-side {response.type_name}: {response.message}"
            )

        # Backward compat: raw exception (shouldn't happen with new server)
        if isinstance(response, Exception):
            raise response

        return response

    def __repr__(self):
        return f"FileProxyFunction({self.func_name!r}, base_dir={self.base_dir})"


def proxy(
    func_name: str,
    *,
    base_dir: Optional[str] = None,
    no_server_timeout: float = DEFAULT_NO_SERVER_TIMEOUT,
    poll_interval: float = 0.1,
) -> FileProxyFunction:
    """Create a proxy callable for a remote function.

    Args:
        func_name: Name of the function (must match server registration).
        base_dir: Override for the data directory.
        no_server_timeout: Seconds to wait for server acknowledgement.
        poll_interval: Seconds between response file checks.

    Returns:
        A callable that behaves like the original function.
    """
    return FileProxyFunction(
        func_name,
        base_dir=base_dir,
        no_server_timeout=no_server_timeout,
        poll_interval=poll_interval,
    )
