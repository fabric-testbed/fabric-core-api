"""#251 — the metrics audit log must rotate correctly with many writer processes.

``./logs/metrics/core-api-metrics.log`` is one file on a bind mount shared by
every audit writer: uWSGI's eight forked workers in flask-server, uvicorn's
workers in fastapi-server, and the worker container. The stdlib
``RotatingFileHandler`` assumes it is the file's only writer, and on alpha-6
(2026-09-13) ``.log.2`` and ``.log.4`` carried mtimes NEWER than ``.log``: a
process kept appending to an inode another process had already rotated away.

The first tests pin each mechanism deterministically with two handler
instances standing in for two processes, and the control asserts the stdlib
handler really does strand the second writer. The stress tests then run real
concurrent processes -- forked from a parent that already built the handler
(uWSGI's master/worker shape) and spawned fresh (separate containers) -- and
account for every line, in global write order.

Each test was checked against a handler with its one defense removed (no
reopen, stdlib offset-based rollover, an inherited lock descriptor) and fails
on it; a scenario precondition is asserted wherever a changed number could
quietly stop exercising the defect.

DB-free, stdlib only.
"""

import logging
import logging.handlers
import multiprocessing
import os
import re
import time

import pytest

from swagger_server.log_handlers import MultiProcessRotatingFileHandler

_PAD = "x" * 40


def _record(message):
    return logging.LogRecord(
        "metricsLogger", logging.INFO, __file__, 0, message, None, None
    )


def _handler(cls, path, max_bytes, backup_count, formatter=None):
    handler = cls(path, "a", max_bytes, backup_count)
    handler.setFormatter(formatter or logging.Formatter("%(message)s"))
    return handler


def _log_files(path):
    """Existing files oldest-first: .log.N ... .log.1, .log."""
    directory, name = os.path.split(path)
    backups = []
    for entry in os.listdir(directory):
        match = re.fullmatch(re.escape(name) + r"\.(\d+)", entry)
        if match:
            backups.append((int(match.group(1)), os.path.join(directory, entry)))
    ordered = [p for _n, p in sorted(backups, reverse=True)]
    if os.path.exists(path):
        ordered.append(path)
    return ordered


def _read(path):
    with open(path) as fh:
        return fh.read().splitlines()


# ---------------------------------------------------------------------------
# The mechanisms, deterministically: two handler instances = two processes
# ---------------------------------------------------------------------------

_STRAND_MAX_BYTES = 220
_STRAND_LINE = "b-after"


def _strand_scenario(cls, path):
    """B opens the file, A writes until it rotates, then B writes one line."""
    a = _handler(cls, path, _STRAND_MAX_BYTES, 5)
    b = _handler(cls, path, _STRAND_MAX_BYTES, 5)
    try:
        b.handle(_record("b-before"))
        n = 0
        while not os.path.exists(path + ".1"):
            a.handle(_record("a-%03d %s" % (n, _PAD)))
            n += 1
        # Precondition: the rotated file has room for B's line. Otherwise a
        # writer that never reopens would simply rotate AGAIN on its stale
        # file and land in the right place by accident.
        assert os.path.getsize(path + ".1") + len(_STRAND_LINE) + 1 < _STRAND_MAX_BYTES
        b.handle(_record(_STRAND_LINE))
    finally:
        a.close()
        b.close()


def test_stdlib_handler_strands_the_other_writer_after_a_rotation(tmp_path):
    # The control. If this ever stops holding, the stdlib has fixed the defect
    # and the custom handler should be re-evaluated rather than kept by habit.
    path = str(tmp_path / "core-api-metrics.log")
    _strand_scenario(logging.handlers.RotatingFileHandler, path)

    assert _STRAND_LINE not in _read(path)
    assert _STRAND_LINE in _read(path + ".1")


def test_multiprocess_handler_follows_the_rotation(tmp_path):
    path = str(tmp_path / "core-api-metrics.log")
    _strand_scenario(MultiProcessRotatingFileHandler, path)

    assert _read(path)[-1] == _STRAND_LINE
    assert _STRAND_LINE not in _read(path + ".1")
    assert not os.path.exists(path + ".2"), "one rotation happened twice"


def test_rollover_is_judged_on_the_file_not_the_writers_own_offset(tmp_path):
    # An O_APPEND stream's offset catches up to EOF on every write, so a stale
    # offset bites exactly once: the first write after a quiet period during
    # which other processes appended. B writes one short line, A fills the file
    # with short lines, then B writes a long one. The stdlib judges B's line
    # against B's own offset (a few bytes) and pushes the file past maxBytes.
    path = str(tmp_path / "core-api-metrics.log")
    max_bytes = 400
    long_line = "b-long " + "y" * 92
    a = _handler(MultiProcessRotatingFileHandler, path, max_bytes, 5)
    b = _handler(MultiProcessRotatingFileHandler, path, max_bytes, 5)
    try:
        b.handle(_record("b-0"))
        while os.path.getsize(path) + len(long_line) + 1 < max_bytes:
            a.handle(_record("a-short"))
        # precondition: A has not rotated, and B's line cannot fit
        assert not os.path.exists(path + ".1")
        b.handle(_record(long_line))
    finally:
        a.close()
        b.close()

    for f in _log_files(path):
        assert os.path.getsize(f) < max_bytes, (f, os.path.getsize(f))
    assert _read(path) == [long_line]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_forked_child_does_not_share_the_parents_file_lock(tmp_path):
    # flock(2) locks belong to the open file description, which a forked child
    # shares. If the child reused the parent's lock descriptor it would "hold"
    # the exclusive lock at the same time and write straight through it.
    path = str(tmp_path / "core-api-metrics.log")
    handler = _handler(MultiProcessRotatingFileHandler, path, 10_000, 3)
    handler.handle(_record("parent-first"))
    child = multiprocessing.get_context("fork").Process(
        target=handler.handle, args=(_record("child-line"),)
    )
    handler._acquire_file_lock()
    try:
        child.start()
        time.sleep(0.5)
        assert "child-line" not in _read(path), "child wrote through the parent's lock"
    finally:
        handler._release_file_lock()
    child.join(10)
    handler.close()

    assert child.exitcode == 0
    assert _read(path) == ["parent-first", "child-line"]


def test_the_lock_is_a_hidden_sidecar_not_a_log_sibling(tmp_path):
    # Audit tooling globs core-api-metrics.log*; an empty lock must not match.
    path = str(tmp_path / "core-api-metrics.log")
    handler = _handler(MultiProcessRotatingFileHandler, path, 10_000, 3)
    handler.handle(_record("one"))
    handler.close()

    assert sorted(os.listdir(tmp_path)) == [
        ".core-api-metrics.log.lock",
        "core-api-metrics.log",
    ]


# ---------------------------------------------------------------------------
# Real concurrency: every line accounted for, in global write order
# ---------------------------------------------------------------------------

_PROCS = 4
_LINES = 400
_MAX_BYTES = 2048
_BACKUPS = 400  # far above what the run needs: any missing line is a real loss
_LINE_RE = re.compile(r"^(?P<stamp>\d{20}) p(?P<proc>\d+) (?P<seq>\d{6}) x+$")
_MAX_LINE = len("%020d p0 000000 " % 0) + 60 + 1


class _WriteOrderFormatter(logging.Formatter):
    """Prefix a system-wide monotonic stamp taken at format time.

    The handler formats inside its cross-process lock, so the stamps of the
    lines on disk record the order they were WRITTEN in, across processes.
    """

    def format(self, record):
        return "%020d %s" % (time.monotonic_ns(), record.getMessage())


def _write_lines(handler, proc):
    for seq in range(_LINES):
        # varying lengths leave slack at rotation, so a writer that never
        # reopens can fit a line into the rotated file instead of re-rotating
        handler.handle(_record("p%d %06d %s" % (proc, seq, "x" * (1 + seq * 7 % 60))))


def _spawned_writer(path, proc):
    handler = _handler(
        MultiProcessRotatingFileHandler,
        path,
        _MAX_BYTES,
        _BACKUPS,
        _WriteOrderFormatter(),
    )
    try:
        _write_lines(handler, proc)
    finally:
        handler.close()


def _assert_every_line_accounted_for(path, ignore_proc=None):
    files = _log_files(path)
    assert len(files) > 10, "the run did not rotate enough to exercise anything"
    seen = set()
    last_stamp = -1
    for f in files:
        size = os.path.getsize(f)
        assert size < _MAX_BYTES, (f, size)
        if f != path:
            # a backup was rotated only when the next line would not fit
            assert size + _MAX_LINE >= _MAX_BYTES, (
                "%s rotated early at %d bytes -- one rotation happened twice"
                % (f, size)
            )
        for line in _read(f):
            match = _LINE_RE.match(line)
            assert match, "torn or interleaved line in %s: %r" % (f, line)
            stamp = int(match.group("stamp"))
            assert stamp >= last_stamp, (
                "%s holds a line written after a line in an older file -- a "
                "writer kept appending to a rotated file" % f
            )
            last_stamp = stamp
            key = (int(match.group("proc")), int(match.group("seq")))
            if key[0] == ignore_proc:
                continue
            assert key not in seen, "duplicated %r" % (key,)
            seen.add(key)
    missing = _PROCS * _LINES - len(seen)
    assert missing == 0, "lost %d lines" % missing


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_forked_writers_sharing_one_handler_lose_nothing(tmp_path):
    # uWSGI shape: the master builds the handler (and has written) before it
    # forks the workers, so every child inherits its stream and lock state.
    path = str(tmp_path / "core-api-metrics.log")
    handler = _handler(
        MultiProcessRotatingFileHandler,
        path,
        _MAX_BYTES,
        _BACKUPS,
        _WriteOrderFormatter(),
    )
    handler.handle(_record("p9 000000 x"))
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_write_lines, args=(handler, i)) for i in range(_PROCS)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
    handler.close()

    assert [p.exitcode for p in procs] == [0] * _PROCS
    _assert_every_line_accounted_for(path, ignore_proc=9)


def test_spawned_writers_with_their_own_handlers_lose_nothing(tmp_path):
    # Separate-container shape: independent interpreters, independent handlers.
    path = str(tmp_path / "core-api-metrics.log")
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_spawned_writer, args=(path, i)) for i in range(_PROCS)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)

    assert [p.exitcode for p in procs] == [0] * _PROCS
    _assert_every_line_accounted_for(path)


# ---------------------------------------------------------------------------
# Failure paths: a transient error must never wedge or split the handler
# ---------------------------------------------------------------------------


class _FailOnceOpen(MultiProcessRotatingFileHandler):
    """Raises from _open() exactly once when armed, like a transient EMFILE."""

    fail_next_open = False
    # not "errors": FileHandler already uses that name for open(errors=...)
    failed_records = None

    def _open(self):
        if self.fail_next_open:
            self.fail_next_open = False
            raise OSError(24, "Too many open files (simulated)")
        return super()._open()

    def handleError(self, record):
        self.failed_records.append(record.getMessage())


def test_a_failed_reopen_does_not_wedge_the_handler(tmp_path):
    # Following another process's rotation closes the held stream and reopens
    # the path. If that reopen fails once and the closed stream is left in
    # place, every later emit raises on it and the process never logs again.
    path = str(tmp_path / "core-api-metrics.log")
    a = _handler(MultiProcessRotatingFileHandler, path, 200, 5)
    b = _handler(_FailOnceOpen, path, 200, 5)
    b.failed_records = []
    try:
        b.handle(_record("b-0"))
        n = 0
        while not os.path.exists(path + ".1"):
            a.handle(_record("a-%03d %s" % (n, _PAD)))
            n += 1
        b.fail_next_open = True
        b.handle(_record("b-1"))  # lost: the reopen it needs fails
        for i in range(2, 6):
            b.handle(_record("b-%d" % i))
    finally:
        a.close()
        b.close()

    assert b.failed_records == ["b-1"]
    written = [line for f in _log_files(path) for line in _read(f)]
    assert [line for line in written if line.startswith("b-")] == [
        "b-0",
        "b-2",
        "b-3",
        "b-4",
        "b-5",
    ]


def test_without_the_lock_it_still_writes_but_never_rotates(tmp_path, capsys):
    # Appending is safe unserialized; rotating is not (two processes rotating
    # at once push a full backup off the end early). An unlockable sidecar
    # must cost rotation, never an audit line, and must say so once.
    path = str(tmp_path / "core-api-metrics.log")
    handler = _handler(MultiProcessRotatingFileHandler, path, 200, 5)

    def _no_lock():
        raise OSError(13, "Permission denied (simulated)")

    handler._acquire_file_lock = _no_lock
    try:
        for i in range(20):
            handler.handle(_record("line-%02d %s" % (i, _PAD)))
    finally:
        handler.close()

    assert _log_files(path) == [path], "rotated without the lock"
    assert len(_read(path)) == 20
    err = capsys.readouterr().err
    assert err.count("cannot lock") == 1, err


def test_a_replaced_lock_file_is_followed(tmp_path):
    # If the sidecar is deleted, a process that opens it afterwards locks a new
    # inode while older processes keep locking the unlinked one -- two locks,
    # no exclusion. Every holder must converge on the file the path names.
    path = str(tmp_path / "core-api-metrics.log")
    lock_path = str(tmp_path / ".core-api-metrics.log.lock")
    a = _handler(MultiProcessRotatingFileHandler, path, 10_000, 3)
    b = _handler(MultiProcessRotatingFileHandler, path, 10_000, 3)
    try:
        a.handle(_record("a-0"))
        os.remove(lock_path)
        b.handle(_record("b-0"))  # creates a fresh sidecar
        a.handle(_record("a-1"))  # must notice and move to it
        on_disk = os.stat(lock_path).st_ino
        assert os.fstat(b._lock_fd).st_ino == on_disk
        assert os.fstat(a._lock_fd).st_ino == on_disk
    finally:
        a.close()
        b.close()
