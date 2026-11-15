"""The supervisors' journal: `.factory/supervisors.log`, written by `factory up` and every `factory agent`
whatever the terminal does with their output (FE-030). Several processes append to it: each write holds a
lock, and the file is rotated once it grows past MAX_BYTES (one previous file kept, `.1`).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator
from pathlib import Path

from factory.state import file_lock

MAX_BYTES = 20 * 1024 * 1024
HEADER = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[([^\]]+)\] ")


def stamp(who: str, msg: str) -> str:
    return f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{who}] {msg}"


def append(path: Path, line: str) -> None:
    """Add one entry (it may span several lines). Never raises: the journal must not stop a supervisor."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path.with_suffix(".lock")):
            try:
                if path.stat().st_size > MAX_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
            except FileNotFoundError:
                pass
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line.rstrip("\n") + "\n")
    except OSError:
        pass


def entries(lines: list[str], agent_id: str | None) -> list[str]:
    """Lines of `agent_id` only (continuation lines go with the entry above them); all when None."""
    if not agent_id:
        return lines
    out, who = [], None
    for line in lines:
        m = HEADER.match(line)
        if m:
            who = m.group(1)
        if who == agent_id:
            out.append(line)
    return out


def tail(path: Path, n: int, agent_id: str | None = None) -> list[str]:
    lines: list[str] = []
    for p in (path.with_name(path.name + ".1"), path):
        try:
            lines += p.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            pass
    picked = entries(lines, agent_id)
    return picked[-n:] if n > 0 else picked


def follow(path: Path, agent_id: str | None = None, poll_s: float = 0.5) -> Iterator[str]:
    """New lines as they are written, across rotations (the file is reopened when it is replaced)."""
    fh, ino, who = None, None, None
    try:
        while True:
            try:
                st = path.stat()
            except FileNotFoundError:
                st = None
            if st and st.st_ino != ino:
                if fh:
                    yield from _drain(fh, agent_id, [who])
                    fh.close()
                fh = open(path, "rb")
                if ino is None:
                    fh.seek(0, os.SEEK_END)     # only what comes after `factory log -f` started
                ino = st.st_ino
            if fh:
                box = [who]
                got = list(_drain(fh, agent_id, box))
                who = box[0]
                yield from got
                if got:
                    continue
            time.sleep(poll_s)
    finally:
        if fh:
            fh.close()


def _drain(fh, agent_id: str | None, who: list) -> Iterator[str]:
    for raw in iter(fh.readline, b""):
        if not raw.endswith(b"\n"):          # being written: read it whole next time
            fh.seek(-len(raw), os.SEEK_CUR)
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\n")
        m = HEADER.match(line)
        if m:
            who[0] = m.group(1)
        if not agent_id or who[0] == agent_id:
            yield line
