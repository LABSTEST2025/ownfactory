"""Registry of running supervisors: `.factory/agents/<id>.json`, valid while its holder keeps `<id>.lock` locked.

The lock is the truth: the kernel releases it when the process dies, however it dies. The JSON file says
what the supervisor is doing (for `factory status` and `factory stop`); one left behind with its lock free
is a supervisor that died without stopping cleanly. POSIX only (fcntl), /proc for orphan detection.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import tempfile
import time
from pathlib import Path

AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class AlreadyRunning(Exception):
    pass


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def check_id(agent_id: str) -> str:
    if not AGENT_ID.match(agent_id):
        raise ValueError(f"identifiant d'agent invalide : {agent_id!r} (lettres, chiffres, . _ -)")
    return agent_id


def _paths(directory: Path, agent_id: str) -> tuple[Path, Path, Path]:
    return directory / f"{agent_id}.lock", directory / f"{agent_id}.json", directory / f"{agent_id}.stop"


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def process_start(pid: int) -> str | None:
    """Start time of a process (clock ticks since boot), to tell it from a later process with the same pid."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rsplit(")", 1)[-1].split()[19]


class Presence:
    """This process's entry in the registry, held from `acquire` to `release`."""

    def __init__(self, directory: Path, agent_id: str, role: str):
        self.dir = Path(directory)
        self.agent_id = check_id(agent_id)
        self.role = role
        self.lock_path, self.info_path, self.stop_path = _paths(self.dir, agent_id)
        self._fh = None
        self._data: dict = {}

    def acquire(self) -> dict | None:
        """Take the id; returns the record a previous holder left behind (it died without releasing)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a")   # non-inheritable: an agent that outlives us must not keep the lock
        for i in range(5):               # `is_alive` probes hold the lock for an instant
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if i == 4:
                    fh.close()
                    other = _read(self.info_path) or {}
                    raise AlreadyRunning(f"un superviseur {self.agent_id} tourne déjà (pid {other.get('pid', '?')}, "
                                         f"rôle {other.get('role', '?')}) : `factory stop --id {self.agent_id}` d'abord")
                time.sleep(0.2)
        self._fh = fh
        previous = _read(self.info_path)
        self.stop_path.unlink(missing_ok=True)   # a request addressed to a previous holder
        self._data = {"id": self.agent_id, "role": self.role, "pid": os.getpid(), "started_at": now_iso(),
                      "task": None, "agent_pid": None, "agent_start": None}
        self.update()
        return previous

    def update(self, **fields: object) -> None:
        if self._fh is None:
            return
        self._data.update(fields, seen_at=now_iso())
        with contextlib.suppress(OSError):
            _write(self.info_path, self._data)

    def stop_requested(self) -> bool:
        return self.stop_path.exists()

    def release(self) -> None:
        if self._fh is None:
            return
        self.info_path.unlink(missing_ok=True)
        self.stop_path.unlink(missing_ok=True)
        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()
        self._fh = None


def is_alive(directory: Path, agent_id: str) -> bool:
    lock, _, _ = _paths(Path(directory), agent_id)
    if not lock.exists():
        return False
    with open(lock, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def records(directory: Path) -> list[dict]:
    """Every supervisor that is running, or died without releasing its entry (`alive` False)."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    out = []
    for info in sorted(directory.glob("*.json")):
        data = _read(info)
        if data and data.get("id") == info.stem:
            out.append(data | {"alive": is_alive(directory, info.stem),
                               "stop_requested": _paths(directory, info.stem)[2].exists()})
    return out


def request_stop(directory: Path, agent_id: str) -> None:
    """Ask a supervisor to exit once its current task is done (it checks between tasks)."""
    _paths(Path(directory), agent_id)[2].write_text(now_iso() + "\n")


def kill_orphan_agent(previous: dict | None, grace_s: float = 10) -> int | None:
    """Kill the agent CLI a dead supervisor left running (its own process group). Returns its pid if it was alive."""
    pid, start = (previous or {}).get("agent_pid"), (previous or {}).get("agent_start")
    if not pid or not start or process_start(pid) != start:
        return None       # gone, or the pid now belongs to another process
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and process_start(pid) == start:
        time.sleep(0.2)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    return pid
