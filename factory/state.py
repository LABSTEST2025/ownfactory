"""Blackboard: the single JSON state file, locked for writes and published atomically.

Readers get a consistent snapshot without locking because every write replaces the
file atomically (write to a temp file, fsync, rename). Writers hold an exclusive
flock for the whole read-modify-write. POSIX only (fcntl).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


class Blackboard:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(".lock")

    def read(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def create(self, state: dict) -> None:
        with file_lock(self.lock_path):
            if self.path.exists():
                raise FileExistsError(self.path)
            self._publish(state)

    @contextlib.contextmanager
    def modify(self) -> Iterator[dict]:
        """Yield the current state; publish it on normal exit, discard it on exception."""
        with file_lock(self.lock_path):
            state = self.read()
            yield state
            self._publish(state)

    def _publish(self, state: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
