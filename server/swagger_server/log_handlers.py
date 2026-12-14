"""Size-rotated file logging that stays correct with several writer processes (#251).

The metrics audit log, ``./logs/metrics/core-api-metrics.log``, is ONE file on a
bind mount shared by every process that writes audit lines: uWSGI's forked
workers in flask-server, uvicorn's workers in fastapi-server, and the worker
container. ``logging.handlers.RotatingFileHandler`` assumes it is the file's
only writer, and with many writers it goes wrong in two ways:

* each process decides to rotate from its OWN stream offset
  (``stream.tell()``), which does not move when another process appends, so
  the file overruns ``maxBytes`` and rollover fires late or twice;
* the process that rotates reopens the path, but every other process keeps
  appending to the renamed inode -- a ``.log.2`` newer than ``.log``, observed
  on alpha-6 2026-09-13 -- and a later rotation can unlink that inode while it
  is still being written, dropping audit lines.

``MultiProcessRotatingFileHandler`` keeps the stdlib's arguments, file names
and rotation scheme, and makes check-rotate-write one critical section across
processes: an exclusive ``flock(2)`` on a hidden sidecar lock file. Inside it,
the stream is reopened if the path no longer names the inode it holds, and the
rollover decision reads the size of the file itself. Audit lines are small
appends, so the lock is held for microseconds.

An audit line outranks rotation hygiene everywhere a choice exists: if the
sidecar cannot be locked the line is still appended (without rotating, which
is the part that races), and a failed reopen costs that one line, never the
handler.

Stdlib only: the worker imports this through ``api_logger`` and must stay lean.
"""

import fcntl
import logging
import logging.handlers
import os
import sys


def _same_file(a, b):
    return (
        a is not None and b is not None and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    )


class MultiProcessRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """A RotatingFileHandler that several processes can share one file with."""

    _lock_fd = None
    _lock_pid = None
    _warned_unlocked_pid = None

    @property
    def lock_filename(self):
        # hidden, so a glob of core-api-metrics.log* never picks it up
        directory, name = os.path.split(self.baseFilename)
        return os.path.join(directory, "." + name + ".lock")

    def _drop_lock_fd(self):
        fd, self._lock_fd, self._lock_pid = self._lock_fd, None, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _acquire_file_lock(self):
        pid = os.getpid()
        if self._lock_pid != pid:
            # flock(2) locks belong to the open file description, and a forked
            # child shares its parent's. uWSGI forks its workers from a master
            # that already built this handler, so an inherited descriptor would
            # let parent and child hold the "exclusive" lock together. Drop the
            # child's copy (the parent's stays open, so nothing is released)
            # and open a description of this process's own.
            self._drop_lock_fd()
        while True:
            if self._lock_fd is None:
                self._lock_fd = os.open(
                    self.lock_filename, os.O_RDWR | os.O_CREAT, 0o644
                )
                self._lock_pid = pid
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            # If the sidecar was deleted or replaced, processes that open it
            # from now on lock a different inode than this descriptor does --
            # two locks, no exclusion. Follow the path before trusting the lock.
            try:
                on_disk = os.stat(self.lock_filename)
            except FileNotFoundError:
                on_disk = None
            if _same_file(on_disk, os.fstat(self._lock_fd)):
                return
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            self._drop_lock_fd()

    def _release_file_lock(self):
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)

    def _warn_unlocked(self, exc):
        pid = os.getpid()
        if self._warned_unlocked_pid == pid:
            return
        self._warned_unlocked_pid = pid
        # stderr, not a logger: this runs inside a handler's emit
        sys.stderr.write(
            "MultiProcessRotatingFileHandler: cannot lock {0} ({1}); appending to "
            "{2} WITHOUT rotation until it can (pid {3})\n".format(
                self.lock_filename, exc, self.baseFilename, pid
            )
        )

    def _reopen_if_rotated(self):
        """Follow a rotation another process made since this one last wrote."""
        if self.stream is None:
            return
        try:
            on_disk = os.stat(self.baseFilename)
        except FileNotFoundError:
            on_disk = None
        if not _same_file(on_disk, os.fstat(self.stream.fileno())):
            # Detach before reopening, as the stdlib's doRollover does: if the
            # open fails, a closed stream left in place would make every later
            # emit fail on it and the process would never log again. With None
            # the next emit simply retries the open.
            stream, self.stream = self.stream, None
            stream.close()
            self.stream = self._open()

    def shouldRollover(self, record):
        """The stdlib decision, judged on the file's size, not this stream's offset."""
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes > 0:
            size = os.fstat(self.stream.fileno()).st_size
            if not size:
                # never roll an empty file (gh-116263)
                return False
            msg = "%s\n" % self.format(record)
            if size + len(msg) >= self.maxBytes:
                # never roll anything but a regular file (bpo-45401)
                if os.path.exists(self.baseFilename) and not os.path.isfile(
                    self.baseFilename
                ):
                    return False
                return True
        return False

    def emit(self, record):
        try:
            try:
                self._acquire_file_lock()
                locked = True
            except OSError as exc:
                locked = False
                self._warn_unlocked(exc)
            try:
                self._reopen_if_rotated()
                # Unserialized rotation is exactly the race this class exists
                # to prevent; unserialized O_APPEND writes are safe. Without the
                # lock, let the file run past maxBytes until it is back.
                if locked and self.shouldRollover(record):
                    self.doRollover()
                logging.FileHandler.emit(self, record)
            finally:
                if locked:
                    self._release_file_lock()
        except Exception:
            self.handleError(record)

    def close(self):
        # under the handler lock, like the stdlib's close: a direct close()
        # racing an emit on another thread must not drop the flock mid-write
        with self.lock:
            try:
                if self._lock_pid == os.getpid():
                    self._drop_lock_fd()
                else:
                    self._lock_fd = self._lock_pid = None
            finally:
                super().close()
