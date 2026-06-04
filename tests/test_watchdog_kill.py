"""Regression tests for with_watchdog()'s subprocess kill path.

The bug these lock in: on idle timeout the watchdog used to call
source.close() to deliver GeneratorExit -> proc.kill(). But the producer
thread is blocked inside the generator on proc.stdout.readline(), so
closing a running generator raised "generator already executing" and the
CLI subprocess was never killed — it leaked and kept eating the shared
subscription quota. The fix: _cli_stream hands its proc handle to the
watchdog via a private "_proc" event, and the watchdog kills it directly.
"""

import threading

import ai_backend


class FakeProc:
    """Minimal subprocess.Popen stand-in. kill() sets an event so a blocked
    'producer' can unblock the way a real readline() does on child EOF."""

    def __init__(self):
        self._alive = True
        self.killed = False
        self.unblock = threading.Event()

    def poll(self):
        return None if self._alive else -9

    def kill(self):
        self.killed = True
        self._alive = False
        self.unblock.set()


def test_watchdog_kills_hung_cli_subprocess():
    proc = FakeProc()

    def hung_source():
        # Mimic _cli_stream: hand over the proc handle, then block waiting for
        # output that never arrives (silent CLI hang) until we are killed.
        yield {"type": "_proc", "proc": proc}
        proc.unblock.wait(timeout=10)

    events = list(ai_backend.with_watchdog(
        hung_source(), idle_timeout=2, heartbeat_every=1,
    ))

    # The subprocess was actually killed (the whole point of the fix).
    assert proc.killed is True
    # The private handshake must never leak to consumers.
    assert all(e.get("type") != "_proc" for e in events)
    # Consumer is told the stream was aborted.
    assert any(e.get("type") == "error" for e in events)


def test_watchdog_passes_tokens_without_killing():
    proc = FakeProc()

    def good_source():
        yield {"type": "_proc", "proc": proc}
        yield {"type": "token", "token": "hi"}
        yield {"type": "done", "text": "hi", "usage": None}

    events = list(ai_backend.with_watchdog(
        good_source(), idle_timeout=5, heartbeat_every=1,
    ))

    assert proc.killed is False
    types = [e.get("type") for e in events]
    assert "_proc" not in types          # swallowed
    assert "token" in types
    assert "done" in types
