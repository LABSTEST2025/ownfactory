"""Project secrets file: `<root>/.env`, read by the supervisor only.

The supervisor adds its variables to its own environment (a variable already set wins); the usual
filtering then applies: agents and checks get none of the secrets (`secret_env`), a provider keeps
its `env_allow`, a reviewer's input commands their `inputs_env_allow`.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from factory import gitops

ENV_FILE = ".env"
EXAMPLE_FILE = ".env.example"
_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


class EnvFileError(Exception):
    pass


def parse(text: str) -> dict[str, str]:
    """`KEY=value` lines; `export ` prefix, blank lines and `#` comments allowed. Single quotes are
    literal, double quotes understand \\n \\" \\\\ ; an unquoted value stops at ` #`. No interpolation."""
    out: dict[str, str] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            raise EnvFileError(f"{ENV_FILE}:{n} : ligne invalide (attendu KEY=valeur)")
        key, val = m.group(1), m.group(2).strip()
        if val[:1] in ("'", '"'):
            q = val[0]
            end = val.find(q, 1) if q == "'" else _closing_dquote(val)
            if end < 0:
                raise EnvFileError(f"{ENV_FILE}:{n} : guillemet non fermé")
            body = val[1:end]
            if q == '"':
                body = re.sub(r'\\(["\\n])', lambda m: "\n" if m.group(1) == "n" else m.group(1), body)
            val = body
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        out[key] = val
    return out


def _closing_dquote(val: str) -> int:
    i = 1
    while i < len(val):
        if val[i] == "\\":
            i += 2
            continue
        if val[i] == '"':
            return i
        i += 1
    return -1


def path(root: Path) -> Path:
    return Path(root) / ENV_FILE


def ensure_untracked(root: Path) -> None:
    if gitops.git(root, "ls-files", "--error-unmatch", "--", ENV_FILE, check=False).returncode == 0:
        raise EnvFileError(f"{ENV_FILE} est suivi par git : ses secrets seraient dans l'historique et dans chaque "
                           f"worktree d'agent. `git rm --cached {ENV_FILE}`, commitez, et changez les clés exposées.")


def load(root: Path, environ: dict[str, str] | None = None) -> list[str]:
    """Add the variables of `<root>/.env` missing from `environ` (default: os.environ). Returns the names
    added. Refuses a tracked .env."""
    p = path(root)
    if not p.is_file():
        return []
    ensure_untracked(root)
    env = os.environ if environ is None else environ
    added = []
    for k, v in parse(p.read_text(encoding="utf-8")).items():
        if k not in env:
            env[k] = v
            added.append(k)
    return added


def deny_args(template: tuple[str, ...], root: Path) -> list[str]:
    """Provider arguments that forbid reading the project's .env ({path} = its absolute path)."""
    if not template or not path(root).is_file():
        return []
    target = str(path(root).resolve())
    return [a.replace("{path}", target) for a in template]
