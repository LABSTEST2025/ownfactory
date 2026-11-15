"""Git operations owned by the supervisor: worktrees, commits, diffs, merges."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

# Supervisor commits and merges are attributed to the factory, not to the human.
IDENTITY = ["-c", "user.name=Software Factory", "-c", "user.email=factory@localhost"]


class GitError(Exception):
    pass


def git(cwd: Path, *args: str, check: bool = True, identity: bool = False) -> subprocess.CompletedProcess:
    cmd = ["git", *(IDENTITY if identity else []), *args]
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} : {(p.stderr or p.stdout).strip()}")
    return p


def toplevel(cwd: Path) -> Path:
    return Path(git(cwd, "rev-parse", "--show-toplevel").stdout.strip())


def has_head(root: Path) -> bool:
    return git(root, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode == 0


def branch_exists(root: Path, branch: str) -> bool:
    return git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0


def is_committed(root: Path, rel: str) -> bool:
    """True if `rel` is tracked and has no uncommitted change."""
    if git(root, "ls-files", "--error-unmatch", "--", rel, check=False).returncode != 0:
        return False
    return git(root, "status", "--porcelain", "--", rel).stdout.strip() == ""


def add_excludes(root: Path, patterns: list[str]) -> None:
    common = Path(git(root, "rev-parse", "--git-common-dir").stdout.strip())
    if not common.is_absolute():
        common = root / common
    exclude = common / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text().splitlines() if exclude.exists() else []
    missing = [p for p in patterns if p not in existing]
    if missing:
        with open(exclude, "a") as fh:
            if existing and existing[-1] != "":
                fh.write("\n")
            fh.write("\n".join(missing) + "\n")


def worktrees_under(root: Path, parent: Path) -> list[Path]:
    """Registered worktrees located inside `parent`."""
    out = []
    for line in git(root, "worktree", "list", "--porcelain").stdout.splitlines():
        if line.startswith("worktree "):
            p = Path(line[len("worktree "):])
            if p.resolve().is_relative_to(parent.resolve()):
                out.append(p)
    return out


def remove_worktree(root: Path, path: Path) -> None:
    git(root, "worktree", "remove", "--force", str(path))


def is_ancestor(root: Path, commit: str, of: str) -> bool:
    return git(root, "merge-base", "--is-ancestor", commit, of, check=False).returncode == 0


def ensure_worktree(root: Path, path: Path, branch: str, base: str) -> bool:
    """Create the worktree (and its branch from `base`) if missing. True if created."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists(root, branch):
        git(root, "worktree", "add", str(path), branch)
    else:
        git(root, "worktree", "add", "-b", branch, str(path), base)
    return True


def sync_with(wt: Path, base: str) -> bool:
    """Merge `base` into the worktree's branch. On conflict, abort and return False."""
    p = git(wt, "merge", "--no-edit", base, check=False, identity=True)
    if p.returncode != 0:
        git(wt, "merge", "--abort", check=False)
        return False
    return True


def commit_all(wt: Path, message: str) -> bool:
    git(wt, "add", "-A")
    if git(wt, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    git(wt, "commit", "--no-verify", "-m", message, identity=True)
    return True


def is_clean(wt: Path) -> bool:
    return git(wt, "status", "--porcelain").stdout.strip() == ""


def has_tracked_changes(wt: Path) -> bool:
    """Modified/deleted/staged tracked files. Untracked files (build or test artefacts) don't count."""
    return git(wt, "status", "--porcelain", "--untracked-files=no").stdout.strip() != ""


def remove_untracked(wt: Path) -> None:
    """Drop untracked, non-ignored files (artefacts left by checks) so they never get committed."""
    git(wt, "clean", "-fd")


def discard_changes(wt: Path) -> None:
    git(wt, "reset", "--hard")
    git(wt, "clean", "-fd")


def diff_since(wt: Path, base: str) -> tuple[str, str]:
    """(stat, full diff) of the worktree branch since it forked from `base`."""
    stat = git(wt, "diff", "--stat", f"{base}...HEAD").stdout
    diff = git(wt, "diff", f"{base}...HEAD").stdout
    return stat, diff


def changed_files(wt: Path, base: str) -> list[str]:
    """Paths changed by the worktree branch since it forked from `base`."""
    return [l for l in git(wt, "diff", "--name-only", f"{base}...HEAD").stdout.splitlines() if l]


def added_files(wt: Path, base: str, ref: str = "HEAD") -> list[str]:
    """Paths `ref` adds (or turns into a link) since it forked from `base`."""
    return [l for l in git(wt, "diff", "--name-only", "--no-renames", "--diff-filter=AT", f"{base}...{ref}").stdout.splitlines() if l]


# Directories a project installs into, never committed (FE-029): a committed one (often a symlink to the
# integration's) replaces the real install of every worktree it reaches.
ENV_DIRS = ("node_modules", ".venv", "venv", "__pycache__")


def environment_paths(wt: Path, files: list[str]) -> list[str]:
    """Among `files`, those under an install directory or that `wt`'s ignore rules exclude."""
    env = [f for f in files if any(part in ENV_DIRS for part in f.split("/"))]
    rest = [f for f in files if f not in env]
    ignored = []
    if rest:
        p = subprocess.run(["git", "check-ignore", "--no-index", "--stdin"], cwd=wt, input="\n".join(rest) + "\n",
                           capture_output=True, text=True)
        ignored = [l for l in p.stdout.splitlines() if l] if p.returncode in (0, 1) else []
    return sorted({*env, *ignored})


def added_lines(wt: Path, base: str) -> list[tuple[str, int, str]]:
    """(file, line number, text) of every line the worktree branch added since it forked from `base`."""
    out, path, line = [], None, 0
    for raw in git(wt, "diff", "-U0", "--no-color", "--no-ext-diff", f"{base}...HEAD").stdout.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            line = int(m.group(1)) if m else 0
        elif raw.startswith("+") and path:
            out.append((path, line, raw[1:]))
            line += 1
    return out


def ls_files(wt: Path) -> list[str]:
    """Tracked files of the worktree, relative paths."""
    return [l for l in git(wt, "ls-files").stdout.splitlines() if l]


def head(wt: Path) -> str:
    return git(wt, "rev-parse", "HEAD").stdout.strip()


def reset_to(wt: Path, commit: str) -> None:
    """Move the worktree's branch back to `commit` and drop every change and untracked file."""
    git(wt, "reset", "--hard", commit)
    git(wt, "clean", "-fd")


def merge_branch(integration_wt: Path, branch: str, message: str) -> tuple[bool, str]:
    """Merge `branch` into the integration worktree. Returns (ok, commit sha or error)."""
    p = git(integration_wt, "merge", "--no-ff", "--no-edit", "-m", message, branch, check=False, identity=True)
    if p.returncode != 0:
        git(integration_wt, "merge", "--abort", check=False)
        return False, (p.stdout + p.stderr).strip()
    return True, git(integration_wt, "rev-parse", "HEAD").stdout.strip()
