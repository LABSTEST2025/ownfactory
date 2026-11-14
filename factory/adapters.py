"""Provider adapters: what an agent CLI needs beyond its command line to run under the factory.

`opencode` (V2) takes skills, permissions and agents from configuration files, not from options, and a
`opencode run` attached to the background service ignores the caller's environment. For each role the
factory writes `.factory/opencode/<role>/opencode.json` — the agent `factory-<role>` with its permissions,
and the role's frozen skills under the documented `skills` key — and runs the CLI with `--standalone`,
`--agent factory-<role>` and `OPENCODE_CONFIG_DIR` pointing to that folder (checked with opencode 2.2.5:
`opencode debug agents --standalone` lists the agent and its rules). The role's skills stay declared in one
place (`roles.*.skills`), and the agent is non-interactive and kept away from the project's secrets
whatever the project's own opencode configuration says (agent rules come last, and the last match wins).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

ADAPTERS = ("opencode",)
OPENCODE_DIRNAME = "opencode"
# Later rules win over opencode's defaults (which *ask* before reading .env: `--auto` would approve it).
OPENCODE_BASE_RULES = [
    {"action": "question", "resource": "*", "effect": "deny"},     # nobody answers: the run would hang
    {"action": "read", "resource": "*.env", "effect": "deny"},
    {"action": "read", "resource": "*.env.*", "effect": "deny"},
    {"action": "read", "resource": "*.env.example", "effect": "allow"},
    {"action": "edit", "resource": "*.env", "effect": "deny"},
    {"action": "edit", "resource": "*.env.*", "effect": "deny"},
    {"action": "skill", "resource": "*", "effect": "deny"},        # only the role's skills, below
]


def skill_id(skill_dir: Path) -> str:
    """opencode names a skill after its folder (the front matter `name` is only a label): permissions match it."""
    return Path(skill_dir).name


def opencode_agent(role: str) -> str:
    return f"factory-{role}"


def opencode_command(cmd: list[str], role: str) -> list[str]:
    """The provider command plus what the adapter needs, unless the command already has it."""
    out = list(cmd)
    if "--standalone" not in out:          # the background service would ignore OPENCODE_CONFIG_DIR
        out.append("--standalone")
    if "--agent" not in out:
        out += ["--agent", opencode_agent(role)]
    return out


def opencode_config_dir(factory_dir: Path, base_dir: Path, role: str, skills: tuple[str, ...]) -> Path:
    """Write (again: the config may have been replaced) the opencode configuration of one role. Written
    atomically and only when it changed: another supervisor of the role may have an agent reading it."""
    d = Path(factory_dir) / OPENCODE_DIRNAME / role
    d.mkdir(parents=True, exist_ok=True)
    dirs = [(Path(base_dir) / rel).resolve() for rel in skills]
    rules = list(OPENCODE_BASE_RULES) + [{"action": "skill", "resource": skill_id(p), "effect": "allow"}
                                         for p in dirs]
    # `skills` lists folders that contain skills (documented form); the rules above keep the role to its own
    roots = sorted({str(p.parent) for p in dirs})
    config = {
        "$schema": "https://opencode.ai/config.json",
        "skills": roots,                    # absolute: relative paths would resolve from the worktree
        "agents": {opencode_agent(role): {
            "description": f"Software factory : rôle {role} (lancé par le superviseur, non interactif)",
            "mode": "primary",
            "hidden": True,
            "permissions": rules,
        }},
    }
    text = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    target = d / "opencode.json"
    if not target.exists() or target.read_text(encoding="utf-8") != text:
        tmp = d / f".opencode.json.{os.getpid()}"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    return d
