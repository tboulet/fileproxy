"""Tests for the fileproxy package."""

import json
import pickle
import threading
import time

import pytest

import fileproxy
from fileproxy.client import proxy
from fileproxy.exceptions import FileProxyError, ServerNotRunningError
from fileproxy.paths import get_heartbeat_file
from fileproxy.server import FileProxyServer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run_server_in_thread(functions, base_dir, duration=5.0, workers=1):
    """Run a real FileProxyServer in a background thread for a limited time."""
    server = FileProxyServer(functions, base_dir=base_dir, workers=workers)

    def _run():
        timer = threading.Timer(duration, server._stop_event.set)
        timer.daemon = True
        timer.start()
        server.run()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    time.sleep(0.15)  # Let scanner start
    return t


# ---------------------------------------------------------------------------
# Parameterize over workers=1 (sequential) and workers=3 (parallel)
# ---------------------------------------------------------------------------

WORKERS_PARAMS = [
    pytest.param(1, id="sequential"),
    pytest.param(3, id="parallel"),
]


# ---------------------------------------------------------------------------
# Basic functionality — both modes
# ---------------------------------------------------------------------------

class TestBasicFunctionality:
    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_simple_function(self, tmp_path, workers):
        def add(a, b):
            return a + b

        _run_server_in_thread({"add": add}, base_dir=str(tmp_path), workers=workers)
        assert proxy("add", base_dir=str(tmp_path), no_server_timeout=5.0)(3, 4) == 7

    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_kwargs(self, tmp_path, workers):
        def greet(name, greeting="Hello"):
            return f"{greeting}, {name}!"

        _run_server_in_thread({"greet": greet}, base_dir=str(tmp_path), workers=workers)
        greet_proxy = proxy("greet", base_dir=str(tmp_path), no_server_timeout=5.0)
        assert greet_proxy("Alice") == "Hello, Alice!"
        assert greet_proxy("Bob", greeting="Hi") == "Hi, Bob!"

    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_complex_return_types(self, tmp_path, workers):
        def get_data():
            return {"key": [1, 2, 3], "nested": {"a": True}}

        _run_server_in_thread({"get_data": get_data}, base_dir=str(tmp_path), workers=workers)
        assert proxy("get_data", base_dir=str(tmp_path), no_server_timeout=5.0)() == {
            "key": [1, 2, 3], "nested": {"a": True}
        }


# ---------------------------------------------------------------------------
# Multiple functions — both modes
# ---------------------------------------------------------------------------

class TestMultipleFunctions:
    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_two_functions(self, tmp_path, workers):
        def multiply(a, b):
            return a * b

        def concat(s1, s2):
            return s1 + s2

        _run_server_in_thread(
            {"multiply": multiply, "concat": concat},
            base_dir=str(tmp_path),
            workers=workers,
        )
        mul = proxy("multiply", base_dir=str(tmp_path), no_server_timeout=5.0)
        cat = proxy("concat", base_dir=str(tmp_path), no_server_timeout=5.0)
        assert mul(3, 5) == 15
        assert cat("foo", "bar") == "foobar"


# ---------------------------------------------------------------------------
# Exception propagation — both modes
# ---------------------------------------------------------------------------

class TestExceptionPropagation:
    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_exception_reraise(self, tmp_path, workers):
        def fail_func():
            raise ValueError("something went wrong")

        _run_server_in_thread({"fail_func": fail_func}, base_dir=str(tmp_path), workers=workers)
        fail = proxy("fail_func", base_dir=str(tmp_path), no_server_timeout=5.0)
        with pytest.raises(ValueError, match="something went wrong"):
            fail()

    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_server_exception_not_fileproxy_error(self, tmp_path, workers):
        def fail_func():
            raise TypeError("wrong type")

        _run_server_in_thread({"fail_func": fail_func}, base_dir=str(tmp_path), workers=workers)
        fail = proxy("fail_func", base_dir=str(tmp_path), no_server_timeout=5.0)
        try:
            fail()
            assert False, "Should have raised"
        except TypeError:
            pass
        except FileProxyError:
            pytest.fail("Server-side exception should NOT be FileProxyError")

    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_unpicklable_exception_fallback(self, tmp_path, workers):
        """Exceptions whose __init__ doesn't survive pickle get a RuntimeError fallback."""
        class BadException(Exception):
            def __init__(self, msg, required_arg):
                self.required_arg = required_arg
                super().__init__(msg)

        def fail_func():
            raise BadException("something broke", required_arg="mandatory")

        _run_server_in_thread({"fail_func": fail_func}, base_dir=str(tmp_path), workers=workers)
        fail = proxy("fail_func", base_dir=str(tmp_path), no_server_timeout=5.0)
        with pytest.raises(RuntimeError, match="Server-side BadException: something broke"):
            fail()


# ---------------------------------------------------------------------------
# Unpicklable response — both modes
# ---------------------------------------------------------------------------

class TestUnpicklableResponse:
    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_unpicklable_response_raises_fileproxy_error(self, tmp_path, workers):
        """If the function returns something that can't be pickled, client gets FileProxyError."""
        def return_lambda():
            return lambda x: x  # lambdas are not picklable

        _run_server_in_thread(
            {"return_lambda": return_lambda},
            base_dir=str(tmp_path),
            workers=workers,
        )
        func = proxy("return_lambda", base_dir=str(tmp_path), no_server_timeout=5.0)
        with pytest.raises(FileProxyError, match="could not serialize the response"):
            func()


# ---------------------------------------------------------------------------
# Timeout — both modes
# ---------------------------------------------------------------------------

class TestTimeout:
    def test_no_server_raises_server_not_running_error(self, tmp_path):
        no_func = proxy("nonexistent", base_dir=str(tmp_path), no_server_timeout=0.5)
        with pytest.raises(ServerNotRunningError, match="Is the fileproxy server running"):
            no_func()

    def test_server_not_running_is_fileproxy_error(self, tmp_path):
        no_func = proxy("nonexistent", base_dir=str(tmp_path), no_server_timeout=0.5)
        with pytest.raises(FileProxyError):
            no_func()

    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_slow_function_does_not_timeout(self, tmp_path, workers):
        """If server acknowledges (_started), client waits indefinitely."""
        def slow_func():
            time.sleep(1.5)
            return "done"

        _run_server_in_thread(
            {"slow_func": slow_func}, base_dir=str(tmp_path),
            duration=10.0, workers=workers,
        )
        slow = proxy("slow_func", base_dir=str(tmp_path), no_server_timeout=0.5)
        assert slow() == "done"


# ---------------------------------------------------------------------------
# Multiple sequential calls — both modes
# ---------------------------------------------------------------------------

class TestMultipleSequentialCalls:
    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_sequential_calls(self, tmp_path, workers):
        counter = {"n": 0}
        lock = threading.Lock()

        def increment():
            with lock:
                counter["n"] += 1
                return counter["n"]

        _run_server_in_thread(
            {"increment": increment}, base_dir=str(tmp_path), workers=workers,
        )
        inc = proxy("increment", base_dir=str(tmp_path), no_server_timeout=5.0)
        results = {inc(), inc(), inc()}
        assert results == {1, 2, 3}


# ---------------------------------------------------------------------------
# Acknowledge before execute — both modes
# ---------------------------------------------------------------------------

class TestAcknowledgeBeforeExecute:
    @pytest.mark.parametrize("workers", WORKERS_PARAMS)
    def test_second_request_acknowledged_during_slow_first(self, tmp_path, workers):
        """A second request gets _started even while first is executing."""
        def slow_func(label):
            time.sleep(1.0)
            return f"done_{label}"

        _run_server_in_thread(
            {"slow": slow_func}, base_dir=str(tmp_path),
            duration=10.0, workers=workers,
        )

        slow1 = proxy("slow", base_dir=str(tmp_path), no_server_timeout=5.0)
        slow2 = proxy("slow", base_dir=str(tmp_path), no_server_timeout=1.0)

        results = {}

        def call1():
            results["r1"] = slow1("first")

        t = threading.Thread(target=call1)
        t.start()

        time.sleep(0.3)  # Let first request start executing

        # Second request: scanner thread should acknowledge it quickly
        results["r2"] = slow2("second")

        t.join(timeout=5)
        assert results["r1"] == "done_first"
        assert results["r2"] == "done_second"


# ---------------------------------------------------------------------------
# Parallel-specific tests
# ---------------------------------------------------------------------------

class TestParallelExecution:
    def test_concurrent_requests_run_in_parallel(self, tmp_path):
        """With workers>1, two slow requests complete faster than 2x duration."""
        def slow_func(label):
            time.sleep(1.0)
            return f"done_{label}"

        _run_server_in_thread(
            {"slow": slow_func}, base_dir=str(tmp_path),
            duration=10.0, workers=3,
        )

        results = {}

        def call(label):
            func = proxy("slow", base_dir=str(tmp_path), no_server_timeout=5.0)
            results[label] = func(label)

        start = time.time()
        threads = [threading.Thread(target=call, args=(f"t{i}",)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        elapsed = time.time() - start

        assert len(results) == 3
        for i in range(3):
            assert results[f"t{i}"] == f"done_t{i}"

        # 3 calls of 1s each should complete in ~1s with 3 workers, not ~3s
        assert elapsed < 2.5, f"Parallel execution too slow: {elapsed:.1f}s (expected < 2.5s)"

    def test_sequential_mode_is_actually_sequential(self, tmp_path):
        """With workers=1, two slow requests take 2x as long."""
        def slow_func(label):
            time.sleep(0.5)
            return f"done_{label}"

        _run_server_in_thread(
            {"slow": slow_func}, base_dir=str(tmp_path),
            duration=10.0, workers=1,
        )

        results = {}

        def call(label):
            func = proxy("slow", base_dir=str(tmp_path), no_server_timeout=5.0)
            results[label] = func(label)

        start = time.time()
        threads = [threading.Thread(target=call, args=(f"t{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        elapsed = time.time() - start

        assert len(results) == 2
        # 2 calls of 0.5s each: sequential should take >= 1.0s
        assert elapsed >= 0.9, f"Sequential execution too fast: {elapsed:.1f}s (expected >= 0.9s)"

    def test_cross_function_parallel(self, tmp_path):
        """Different functions execute in parallel, not blocking each other."""
        def slow_a():
            time.sleep(1.0)
            return "a_done"

        def slow_b():
            time.sleep(1.0)
            return "b_done"

        _run_server_in_thread(
            {"func_a": slow_a, "func_b": slow_b},
            base_dir=str(tmp_path),
            duration=10.0,
            workers=2,
        )

        results = {}

        def call_a():
            results["a"] = proxy("func_a", base_dir=str(tmp_path), no_server_timeout=5.0)()

        def call_b():
            results["b"] = proxy("func_b", base_dir=str(tmp_path), no_server_timeout=5.0)()

        start = time.time()
        ta = threading.Thread(target=call_a)
        tb = threading.Thread(target=call_b)
        ta.start()
        tb.start()
        ta.join(timeout=10)
        tb.join(timeout=10)
        elapsed = time.time() - start

        assert results["a"] == "a_done"
        assert results["b"] == "b_done"
        # Both 1s calls in parallel should complete in ~1s, not ~2s
        assert elapsed < 2.0, f"Cross-function not parallel: {elapsed:.1f}s (expected < 2.0s)"


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Server conflict
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Workers parameter validation
# ---------------------------------------------------------------------------

class TestWorkersValidation:
    def test_workers_zero_raises(self, tmp_path):
        with pytest.raises(ValueError, match="workers must be >= 1"):
            FileProxyServer({"noop": lambda: None}, base_dir=str(tmp_path), workers=0)

    def test_workers_negative_raises(self, tmp_path):
        with pytest.raises(ValueError, match="workers must be >= 1"):
            FileProxyServer({"noop": lambda: None}, base_dir=str(tmp_path), workers=-1)


# ---------------------------------------------------------------------------
# Default path
# ---------------------------------------------------------------------------

class TestDefaultPath:
    def test_default_path_is_home_cache(self):
        """Default base_dir should be ~/.cache/fileproxy/."""
        from fileproxy.paths import get_base_dir
        from pathlib import Path

        default = get_base_dir(None)
        expected = Path.home() / ".cache" / "fileproxy"
        assert default == expected
