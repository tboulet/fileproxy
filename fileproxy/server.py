"""
FileProxy server — runs on a node with internet access.

Polls for serialized function call requests, executes the registered
function, and writes the result (or exception) back.

Usage:
    import fileproxy

    def my_api_call(*args, **kwargs):
        return requests.post(*args, **kwargs)

    if __name__ == "__main__":
        fileproxy.run_server({"my_api_call": my_api_call})
"""

import json
import logging
import os
import pickle
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from fileproxy.exceptions import FileProxyError, _ExceptionWrapper
from fileproxy.paths import (
    get_base_dir,
    get_func_input_dir,
    get_func_output_dir,
    get_heartbeat_file,
    get_stop_file,
)

logger = logging.getLogger("fileproxy.server")

# Heartbeat update interval (seconds)
HEARTBEAT_INTERVAL = 2.0

# Max age of log files to keep on startup (seconds) — 7 days
MAX_LOG_AGE_SECONDS = 7 * 24 * 3600


class FileProxyServer:
    """File-based RPC server.

    Watches input directories for pickled (args, kwargs) request files,
    calls the registered function, and writes the result to the output
    directory.

    Architecture:
        - A scanner thread continuously polls for new request files and
          creates _started sentinels immediately. This guarantees fast
          acknowledgement even while a slow function is executing.
        - The main thread pulls from a work queue and executes functions
          sequentially.

    Safety mechanisms:
        - Atomic writes: response written to .tmp then renamed.
        - Started sentinel: created by scanner thread as soon as a request
          is detected, before execution begins.
        - Exception propagation: function exceptions are pickled and re-raised
          on the client side.
        - Cleanup: request and sentinel files removed after processing.
        - Startup cleanup: stale data files and old log files are cleared.
        - Heartbeat: server writes a heartbeat JSON file periodically with
          status info, enabling clients to check if the server is alive.
        - Conflict detection: on startup, checks for an existing heartbeat
          and warns/refuses if another server appears to be running.
    """

    def __init__(
        self,
        functions: Dict[str, Callable],
        *,
        base_dir: Optional[str] = None,
        poll_interval: float = 0.2,
        force: bool = False,
        workers: int = 1,
    ):
        """Initialize the server.

        Args:
            functions: Mapping of function name -> callable.
            base_dir: Override for the data directory. Defaults to
                      FILEPROXY_DIR env var or ~/.cache/fileproxy/.
            poll_interval: Seconds between polling cycles.
            force: If True, start even if another server appears to be running
                   on the same base_dir. The existing server's heartbeat is
                   overwritten.
            workers: Number of worker threads for executing functions.
                     1 = sequential execution (default).
                     2+ = parallel execution via thread pool.

        Raises:
            FileProxyError: If another server is detected and force=False.
            ValueError: If workers < 1.
        """
        if workers < 1:
            raise ValueError(f"workers must be >= 1, got {workers}")

        self.functions = functions
        self.poll_interval = poll_interval
        self.workers = workers
        self.base_dir = get_base_dir(base_dir)
        self._pid = os.getpid()
        self._heartbeat_file = get_heartbeat_file(self.base_dir)
        self._last_heartbeat_time = 0.0
        self._requests_processed = 0
        self._currently_processing: Optional[str] = None
        self._stop_event = threading.Event()

        # Work queue: scanner thread puts (func_name, req_file, started_file)
        self._work_queue: queue.Queue[Tuple[str, Path, Path]] = queue.Queue()

        # Check for existing server
        self._check_existing_server(force)

        # Create and clean directories for each registered function
        for func_name in self.functions:
            input_dir = get_func_input_dir(self.base_dir, func_name)
            output_dir = get_func_output_dir(self.base_dir, func_name)
            input_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)

            # Clear stale files from previous runs
            for f in input_dir.glob("*"):
                f.unlink()
            for f in output_dir.glob("*"):
                f.unlink()

        # Setup logging
        log_dir = self.base_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_old_logs(log_dir)
        log_file = log_dir / f"server_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

        # Add file handler if not already configured
        if not logger.handlers:
            logger.setLevel(logging.INFO)
            file_handler = logging.FileHandler(log_file)
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
            )
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(
                logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
            )
            logger.addHandler(file_handler)
            logger.addHandler(stream_handler)

        func_names = ", ".join(self.functions.keys())
        mode = "parallel" if self.workers > 1 else "sequential"
        logger.info(
            f"FileProxyServer initialized. "
            f"Functions: [{func_names}]. "
            f"Workers: {self.workers} ({mode}). "
            f"Base dir: {self.base_dir}. "
            f"PID: {self._pid}"
        )

    def _check_existing_server(self, force: bool) -> None:
        """Check if another server is already running on this base_dir.

        A server is considered alive if its heartbeat file exists and was
        updated within the last 30 seconds.

        Args:
            force: If True, signal the existing server to stop (via a stop
                   sentinel file), wait for it to shut down, then proceed.

        Raises:
            FileProxyError: If another server is detected and force=False.
        """
        # Clean up any leftover stop file from a previous force
        stop_file = get_stop_file(self.base_dir)
        stop_file.unlink(missing_ok=True)

        if not self._heartbeat_file.exists():
            return

        try:
            with open(self._heartbeat_file, "r") as f:
                heartbeat = json.load(f)

            last_update = heartbeat.get("last_update_epoch", 0)
            age = time.time() - last_update
            old_pid = heartbeat.get("pid", "unknown")

            if age < 30:
                msg = (
                    f"Another fileproxy server appears to be running on the same "
                    f"base_dir ({self.base_dir}).\n"
                    f"  PID: {old_pid}, last heartbeat: {age:.1f}s ago\n"
                    f"  Functions: {heartbeat.get('functions', 'unknown')}\n"
                )
                if force:
                    logger.warning(msg + "Forcing startup — requesting old server to stop.")
                    self._request_old_server_stop()
                else:
                    raise FileProxyError(
                        msg + "Use force=True to override, or use a different base_dir."
                    )
            else:
                logger.info(
                    f"Found stale heartbeat from PID {old_pid} "
                    f"({age:.0f}s old). Cleaning up."
                )
        except (json.JSONDecodeError, OSError):
            pass  # Corrupted or unreadable heartbeat — proceed

    def _request_old_server_stop(self, timeout: float = 10.0) -> None:
        """Write a stop sentinel and wait for the old server to shut down.

        The old server's scanner thread checks for this file and triggers
        shutdown when it detects it.

        Args:
            timeout: Max seconds to wait for the old server to stop.
        """
        stop_file = get_stop_file(self.base_dir)
        stop_file.touch()

        start = time.time()
        while time.time() - start < timeout:
            if not self._heartbeat_file.exists():
                logger.info("Old server has stopped.")
                stop_file.unlink(missing_ok=True)
                return
            # Check if heartbeat went stale (server stopped but didn't clean up)
            try:
                with open(self._heartbeat_file, "r") as f:
                    hb = json.load(f)
                age = time.time() - hb.get("last_update_epoch", 0)
                if age > 10:
                    logger.info("Old server heartbeat went stale — assuming stopped.")
                    self._heartbeat_file.unlink(missing_ok=True)
                    stop_file.unlink(missing_ok=True)
                    return
            except (json.JSONDecodeError, OSError):
                pass
            time.sleep(0.5)

        # Timeout — proceed anyway, clean up
        logger.warning(
            f"Old server did not stop within {timeout}s. Proceeding anyway."
        )
        self._heartbeat_file.unlink(missing_ok=True)
        stop_file.unlink(missing_ok=True)

    def _write_heartbeat(self) -> None:
        """Write/update the heartbeat file with current server status."""
        now = time.time()
        if now - self._last_heartbeat_time < HEARTBEAT_INTERVAL:
            return

        heartbeat = {
            "pid": self._pid,
            "functions": list(self.functions.keys()),
            "started_at": getattr(self, "_started_at", None),
            "last_update": datetime.now().isoformat(),
            "last_update_epoch": now,
            "requests_processed": self._requests_processed,
            "currently_processing": self._currently_processing,
            "base_dir": str(self.base_dir),
        }

        try:
            tmp_file = self._heartbeat_file.with_suffix(".tmp")
            with open(tmp_file, "w") as f:
                json.dump(heartbeat, f, indent=2)
            tmp_file.rename(self._heartbeat_file)
            self._last_heartbeat_time = now
        except OSError as e:
            logger.debug(f"Failed to write heartbeat: {e}")

    def _remove_heartbeat(self) -> None:
        """Remove the heartbeat file on shutdown."""
        try:
            self._heartbeat_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _cleanup_old_logs(self, log_dir: Path) -> None:
        """Remove log files older than MAX_LOG_AGE_SECONDS."""
        now = time.time()
        for log_file in log_dir.glob("server_*.log"):
            try:
                age = now - log_file.stat().st_mtime
                if age > MAX_LOG_AGE_SECONDS:
                    log_file.unlink()
            except OSError:
                pass

    def _scanner_loop(self) -> None:
        """Background thread: scan for new requests and acknowledge them.

        Runs continuously, creating _started sentinels for any new request
        files found. This ensures fast acknowledgement even when the main
        thread is blocked executing a slow function.

        Also checks for a stop sentinel file, which signals this server
        to shut down (used by force=True on a new server).
        """
        seen_files: Dict[str, set] = {name: set() for name in self.functions}
        stop_file = get_stop_file(self.base_dir)

        while not self._stop_event.is_set():
            # Check for stop sentinel
            if stop_file.exists():
                logger.info("Stop sentinel detected — shutting down.")
                self._stop_event.set()
                break

            for func_name in self.functions:
                input_dir = get_func_input_dir(self.base_dir, func_name)
                output_dir = get_func_output_dir(self.base_dir, func_name)

                for req_file in sorted(input_dir.glob("request_*.pkl")):
                    if req_file.name in seen_files[func_name]:
                        continue

                    seen_files[func_name].add(req_file.name)

                    # Create _started sentinel immediately
                    started_file = output_dir / f"{req_file.stem}_started"
                    started_file.touch()

                    # Enqueue for execution
                    self._work_queue.put((func_name, req_file, started_file))
                    logger.info(f"[{func_name}] Acknowledged {req_file.name}")

            # Also update heartbeat from scanner thread
            self._write_heartbeat()

            self._stop_event.wait(timeout=self.poll_interval)

    def _execute_request(self, func_name: str, req_file: Path, started_file: Path) -> None:
        """Execute a single request: load, call function, write response.

        This method is called either from the main thread (sequential mode)
        or from a thread pool worker (parallel mode).
        """
        func = self.functions[func_name]
        output_dir = get_func_output_dir(self.base_dir, func_name)

        self._currently_processing = f"{func_name}/{req_file.name}"
        logger.info(f"[{func_name}] Executing {req_file.name}")

        try:
            # Load request
            with open(req_file, "rb") as f:
                args, kwargs = pickle.load(f)

            # Execute function
            try:
                response = func(*args, **kwargs)
            except Exception as e:
                logger.error(f"[{func_name}] Function error: {e}")
                # Wrap exception with fallback info for safe pickling
                try:
                    exc_bytes = pickle.dumps(e)
                except Exception:
                    exc_bytes = None
                response = _ExceptionWrapper(
                    exception_bytes=exc_bytes,
                    type_name=type(e).__name__,
                    message=str(e),
                )

            # Atomic write: .tmp -> rename
            resp_file = output_dir / req_file.name
            tmp_file = resp_file.with_suffix(".tmp")
            try:
                with open(tmp_file, "wb") as f:
                    pickle.dump(response, f)
            except Exception as pickle_err:
                logger.error(
                    f"[{func_name}] Cannot pickle response: {pickle_err}"
                )
                # Write a FileProxyError so the client doesn't hang
                error = FileProxyError(
                    f"Server could not serialize the response: {pickle_err}"
                )
                response = _ExceptionWrapper(
                    exception_bytes=pickle.dumps(error),
                    type_name="FileProxyError",
                    message=str(error),
                )
                with open(tmp_file, "wb") as f:
                    pickle.dump(response, f)
            tmp_file.rename(resp_file)

            # Cleanup
            req_file.unlink(missing_ok=True)
            started_file.unlink(missing_ok=True)

            self._requests_processed += 1
            self._currently_processing = None
            logger.info(f"[{func_name}] Done {req_file.name}")

        except Exception as e:
            self._currently_processing = None
            logger.error(
                f"[{func_name}] Server error processing {req_file.name}: {e}"
            )

    def run(self):
        """Start the server. Blocks forever (until KeyboardInterrupt).

        Launches a scanner thread for request acknowledgement, then
        processes the work queue — either sequentially (workers=1) or
        via a thread pool (workers>1).
        """
        self._started_at = datetime.now().isoformat()
        logger.info("Server running. Press Ctrl+C to stop.")

        # Start scanner thread
        scanner = threading.Thread(target=self._scanner_loop, daemon=True)
        scanner.start()

        try:
            if self.workers == 1:
                # Sequential mode: execute in main thread
                while not self._stop_event.is_set():
                    try:
                        func_name, req_file, started_file = self._work_queue.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    self._execute_request(func_name, req_file, started_file)
            else:
                # Parallel mode: submit to thread pool
                with ThreadPoolExecutor(max_workers=self.workers) as pool:
                    while not self._stop_event.is_set():
                        try:
                            func_name, req_file, started_file = self._work_queue.get(timeout=0.5)
                        except queue.Empty:
                            continue
                        pool.submit(self._execute_request, func_name, req_file, started_file)

            logger.info("Server shut down.")
        except KeyboardInterrupt:
            logger.info("Server stopped by user.")
        finally:
            self._stop_event.set()
            self._remove_heartbeat()


def run_server(
    functions: Dict[str, Callable],
    *,
    base_dir: Optional[str] = None,
    poll_interval: float = 0.2,
    force: bool = False,
    workers: int = 1,
):
    """Convenience function to create and run a FileProxyServer.

    Args:
        functions: Mapping of function name -> callable.
        base_dir: Override for the data directory.
        poll_interval: Seconds between polling cycles.
        force: If True, start even if another server is detected (shut down the existing one).
        workers: Number of worker threads (1 = sequential, 2+ = parallel).

    Raises:
        FileProxyError: If another server is detected and force=False.
    """
    server = FileProxyServer(
        functions,
        base_dir=base_dir,
        poll_interval=poll_interval,
        force=force,
        workers=workers,
    )
    server.run()
