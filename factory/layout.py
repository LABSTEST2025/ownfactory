"""Where the factory keeps its runtime files inside the target project."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DIRNAME = ".factory"
ARCHIVE_DIRNAME = ".factory-runs"   # finished runs moved here by `factory clean`
SCRATCH_DIRNAME = ".factory-scratch"  # agents' throwaway files (screenshots, films), never committed


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def dir(self) -> Path:
        return self.root / DIRNAME

    @property
    def config(self) -> Path:
        return self.dir / "config.toml"

    @property
    def state(self) -> Path:
        return self.dir / "state.json"

    @property
    def merge_lock(self) -> Path:
        return self.dir / "merge.lock"

    @property
    def logs(self) -> Path:
        return self.dir / "logs"

    @property
    def supervisors_log(self) -> Path:
        """Journal of `factory up` and of every supervisor (see runlog.py)."""
        return self.dir / "supervisors.log"

    @property
    def errors(self) -> Path:
        return self.dir / "errors"

    @property
    def notes(self) -> Path:
        """Standing human instructions (`factory note --global`), put in every doer and reviewer prompt."""
        return self.dir / "notes.md"

    @property
    def agents(self) -> Path:
        """Registry of running supervisors (see presence.py)."""
        return self.dir / "agents"

    def result_stash(self, task_id: str) -> Path:
        """An agent's result, moved out of the worktree while the supervisor processes it: kept there if
        the supervisor stops midway, so that it resumes from it instead of running the agent again."""
        return self.dir / "results" / task_id / ".factory-result.json"

    @property
    def worktrees(self) -> Path:
        return self.dir / "worktrees"

    @property
    def integration_wt(self) -> Path:
        return self.worktrees / "_integration"

    def task_wt(self, task_id: str) -> Path:
        return self.worktrees / task_id

    @staticmethod
    def task_branch(task_id: str) -> str:
        return f"factory/task/{task_id}"
