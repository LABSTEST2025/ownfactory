"""Machine resources shared by the supervisors of a run, as numbered lock files under `.factory/slots/`.

- `limited(dir, "install", 1)`: at most N holders at once (counting semaphore); others wait their turn.
- `Slot(dir, "port")`: one index per supervisor for its lifetime (0, 1, 2…), the smallest free one, so
  that concurrent checks get distinct port ranges.
A lock is released by the kernel when its holder dies: a crashed supervisor never keeps a slot.
"""

from __future__ import annotations

import contextlib
import fcntl
import time
from collections.abc import Callable, Iterator
from pathlib import Path

MAX_SLOTS = 1000


def _try(path: Path):
    fh = open(path, "a")          # non-inheritable: commands run under the slot must not keep it
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


@contextlib.contextmanager
def limited(directory: Path, name: str, limit: int, on_wait: Callable[[], None] | None = None,
            poll_s: float = 1.0) -> Iterator[int | None]:
    """Hold one of `limit` slots named `name` (no limit when `limit` <= 0); `on_wait` is called once if
    all are taken."""
    if limit <= 0:
        yield None
        return
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    waited = False
    while True:
        for i in range(limit):
            fh = _try(directory / f"{name}-{i}.lock")
            if fh is None:
                continue
            try:
                yield i
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
            return
        if not waited and on_wait:
            on_wait()
        waited = True
        time.sleep(poll_s)


class Slot:
    """The smallest free index of `name`, held until `release` (or the process's death)."""

    def __init__(self, directory: Path, name: str):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        for i in range(MAX_SLOTS):
            fh = _try(directory / f"{name}-{i}.lock")
            if fh is not None:
                self.index, self._fh = i, fh
                return
        raise RuntimeError(f"plus de {MAX_SLOTS} emplacements {name} occupés dans {directory}")

    def __del__(self) -> None:     # a holder dropped without `release` (never closed): free the slot
        self.release()

    def release(self) -> None:
        if getattr(self, "_fh", None) is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
