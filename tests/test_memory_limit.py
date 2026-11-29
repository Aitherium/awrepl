"""Each worker caps its own address space, so a runaway allocation is a MemoryError
the session reports, not a kernel OOM kill that takes the host daemon with it."""

import sys

import pytest
from awrepl import ReplSession
from awrepl.worker import MAX_AS_ENV, apply_memory_limit

posix = pytest.mark.skipif(sys.platform == "win32", reason="RLIMIT_AS is POSIX-only")


def test_zero_or_junk_disables_the_cap():
    assert apply_memory_limit({MAX_AS_ENV: "0"}) is None
    assert apply_memory_limit({MAX_AS_ENV: "lots"}) is None


@posix
def test_a_runaway_allocation_is_a_memory_error_and_the_worker_lives(monkeypatch):
    monkeypatch.setenv(MAX_AS_ENV, "1024")
    session = ReplSession("t-memlimit")
    try:
        session.execute("x = 41")
        result = session.execute("big = bytearray(4 << 30)")
        assert result.exception is not None and result.exception.startswith("MemoryError")
        # same worker: the namespace survived
        after = session.execute("x + 1")
        assert after.exception is None and after.value == "42"
        assert session.restarts == 0
    finally:
        session.close()
