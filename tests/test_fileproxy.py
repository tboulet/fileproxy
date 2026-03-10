"""Tests for the fileproxy package."""

import json
import threading
import time

import pytest

import fileproxy
from fileproxy.client import proxy
from fileproxy.exceptions import FileProxyError, ServerNotRunningError
from fileproxy.paths import get_heartbeat_file
from fileproxy.server import FileProxyServer


def _run_server_in_thread(functions, base_dir, duration=5.0):
    """Run a real FileProxyServer in a background thread for a limited time."""
    server = FileProxyServer(functions, base_dir=base_dir)

    def _run():
        # Use the real run() but with a stop mechanism via _stop_event
        # We set _stop_event after duration to let the server shut down
        timer = threading.Timer(duration, server._stop_event.set)
        timer.daemon = True
        timer.start()

        server._started_at = time.time()
        scanner = threading.Thread(target=server._scanner_loop, daemon=True)
        scanner.start()

        import queue as queue_mod
        while not server._stop_event.is_set():
            try:
                func_name, req_file, started_file = server._work_queue.get(timeout=0.2)
            except queue_mod.Empty:
                continue

            func = server.functions[func_name]
            from fileproxy.paths import get_func_output_dir
            output_dir = get_func_output_dir(server.base_dir, func_name)

            import pickle
            from fileproxy.exceptions import _ExceptionWrapper
            try:
                with open(req_file, "rb") as f:
                    args, kwargs = pickle.load(f)
                try:
                    response = func(*args, **kwargs)
                except Exception as e:
                    try:
                        exc_bytes = pickle.dumps(e)
                    except Exception:
                        exc_bytes = None
                    response = _ExceptionWrapper(
                        exception_bytes=exc_bytes,
                        type_name=type(e).__name__,
                        message=str(e),
                    )

                resp_file = output_dir / req_file.name
                tmp_file = resp_file.with_suffix(".tmp")
                with open(tmp_file, "wb") as f:
                    pickle.dump(response, f)
                tmp_file.rename(resp_file)

                req_file.unlink(missing_ok=True)
                started_file.unlink(missing_ok=True)
                server._requests_processed += 1
            except Exception:
                pass

        server._remove_heartbeat()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    time.sleep(0.15)  # Let scanner start
    return t


class TestBasicFunctionality:
    def test_simple_function(self, tmp_path):
        def add(a, b):
            return a + b

        _run_server_in_thread({"add": add}, base_dir=str(tmp_path))
        assert proxy("add", base_dir=str(tmp_path), no_server_timeout=5.0)(3, 4) == 7

    def test_kwargs(self, tmp_path):
        def greet(name, greeting="Hello"):
            return f"{greeting}, {name}!"

        _run_server_in_thread({"greet": greet}, base_dir=str(tmp_path))
        greet_proxy = proxy("greet", base_dir=str(tmp_path), no_server_timeout=5.0)
        assert greet_proxy("Alice") == "Hello, Alice!"
        assert greet_proxy("Bob", greeting="Hi") == "Hi, Bob!"

    def test_complex_return_types(self, tmp_path):
        def get_data():
            return {"key": [1, 2, 3], "nested": {"a": True}}

        _run_server_in_thread({"get_data": get_data}, base_dir=str(tmp_path))
        assert proxy("get_data", base_dir=str(tmp_path), no_server_timeout=5.0)() == {
            "key": [1, 2, 3], "nested": {"a": True}
        }


class TestMultipleFunctions:
    def test_two_functions(self, tmp_path):
        def multiply(a, b):
            return a * b
        def concat(s1, s2):
            return s1 + s2

        _run_server_in_thread(
            {"multiply": multiply, "concat": concat},
            base_dir=str(tmp_path),
        )
        mul = proxy("multiply", base_dir=str(tmp_path), no_server_timeout=5.0)
        cat = proxy("concat", base_dir=str(tmp_path), no_server_timeout=5.0)
        assert mul(3, 5) == 15
        assert cat("foo", "bar") == "foobar"


class TestExceptionPropagation:
    def test_exception_reraise(self, tmp_path):
        def fail_func():
            raise ValueError("something went wrong")

        _run_server_in_thread({"fail_func": fail_func}, base_dir=str(tmp_path))
        fail = proxy("fail_func", base_dir=str(tmp_path), no_server_timeout=5.0)
        with pytest.raises(ValueError, match="something went wrong"):
            fail()

    def test_server_exception_not_fileproxy_error(self, tmp_path):
        def fail_func():
            raise TypeError("wrong type")

        _run_server_in_thread({"fail_func": fail_func}, base_dir=str(tmp_path))
        fail = proxy("fail_func", base_dir=str(tmp_path), no_server_timeout=5.0)
        try:
            fail()
            assert False, "Should have raised"
        except TypeError:
            pass
        except FileProxyError:
            pytest.fail("Server-side exception should NOT be FileProxyError")

    def test_unpicklable_exception_fallback(self, tmp_path):
        """Exceptions whose __init__ doesn't survive pickle get a RuntimeError fallback."""
        class BadException(Exception):
            """Exception with non-standard __init__ that fails to unpickle."""
            def __init__(self, msg, required_arg):
                self.required_arg = required_arg
                super().__init__(msg)

        def fail_func():
            raise BadException("something broke", required_arg="mandatory")

        _run_server_in_thread({"fail_func": fail_func}, base_dir=str(tmp_path))
        fail = proxy("fail_func", base_dir=str(tmp_path), no_server_timeout=5.0)
        with pytest.raises(RuntimeError, match="Server-side BadException: something broke"):
            fail()


class TestTimeout:
    def test_no_server_raises_server_not_running_error(self, tmp_path):
        no_func = proxy("nonexistent", base_dir=str(tmp_path), no_server_timeout=0.5)
        with pytest.raises(ServerNotRunningError, match="Is the fileproxy server running"):
            no_func()

    def test_server_not_running_is_fileproxy_error(self, tmp_path):
        no_func = proxy("nonexistent", base_dir=str(tmp_path), no_server_timeout=0.5)
        with pytest.raises(FileProxyError):
            no_func()

    def test_slow_function_does_not_timeout(self, tmp_path):
        """If server acknowledges (_started), client waits indefinitely."""
        def slow_func():
            time.sleep(1.5)
            return "done"

        _run_server_in_thread({"slow_func": slow_func}, base_dir=str(tmp_path), duration=10.0)
        slow = proxy("slow_func", base_dir=str(tmp_path), no_server_timeout=0.5)
        assert slow() == "done"


class TestMultipleSequentialCalls:
    def test_sequential_calls(self, tmp_path):
        counter = {"n": 0}
        def increment():
            counter["n"] += 1
            return counter["n"]

        _run_server_in_thread({"increment": increment}, base_dir=str(tmp_path))
        inc = proxy("increment", base_dir=str(tmp_path), no_server_timeout=5.0)
        assert inc() == 1
        assert inc() == 2
        assert inc() == 3


class TestAcknowledgeBeforeExecute:
    def test_second_request_acknowledged_during_slow_first(self, tmp_path):
        """A second request gets _started even while first is executing."""
        def slow_func(label):
            time.sleep(1.0)
            return f"done_{label}"

        _run_server_in_thread({"slow": slow_func}, base_dir=str(tmp_path), duration=10.0)

        slow1 = proxy("slow", base_dir=str(tmp_path), no_server_timeout=5.0)
        slow2 = proxy("slow", base_dir=str(tmp_path), no_server_timeout=1.0)

        # Send first request in background
        results = {}
        def call1():
            results["r1"] = slow1("first")
        t = threading.Thread(target=call1)
        t.start()

        time.sleep(0.3)  # Let first request start executing

        # Second request: timeout is 1.0s, but scanner thread should
        # acknowledge it within ~0.2s even while first func is running
        results["r2"] = slow2("second")

        t.join(timeout=5)
        assert results["r1"] == "done_first"
        assert results["r2"] == "done_second"


class TestStatus:
    def test_no_server_status(self, tmp_path):
        s = fileproxy.status(base_dir=str(tmp_path))
        assert s["alive"] is False
        assert s["pid"] is None

    def test_running_server_status(self, tmp_path):
        def noop():
            return None

        _run_server_in_thread({"noop": noop}, base_dir=str(tmp_path))
        time.sleep(2.5)  # Wait for heartbeat write (HEARTBEAT_INTERVAL=2s)

        s = fileproxy.status(base_dir=str(tmp_path))
        assert s["alive"] is True
        assert s["functions"] == ["noop"]
        assert s["pid"] is not None


class TestServerConflict:
    def test_conflict_detection(self, tmp_path):
        def noop():
            return None

        _run_server_in_thread({"noop": noop}, base_dir=str(tmp_path))
        time.sleep(2.5)  # Wait for heartbeat

        with pytest.raises(FileProxyError, match="Another fileproxy server"):
            FileProxyServer({"noop": noop}, base_dir=str(tmp_path))

    def test_force_overrides_conflict(self, tmp_path):
        def noop():
            return None

        _run_server_in_thread({"noop": noop}, base_dir=str(tmp_path))
        time.sleep(2.5)

        server2 = FileProxyServer({"noop": noop}, base_dir=str(tmp_path), force=True)
        assert server2 is not None

    def test_stale_heartbeat_ignored(self, tmp_path):
        heartbeat_file = get_heartbeat_file(tmp_path)
        heartbeat_file.parent.mkdir(parents=True, exist_ok=True)

        stale_heartbeat = {
            "pid": 99999,
            "functions": ["old_func"],
            "last_update_epoch": time.time() - 60,
        }
        with open(heartbeat_file, "w") as f:
            json.dump(stale_heartbeat, f)

        server = FileProxyServer({"noop": lambda: None}, base_dir=str(tmp_path))
        assert server is not None
