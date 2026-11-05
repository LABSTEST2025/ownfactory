"""Pipeline configuration: loading, validation, freezing into the project."""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

DEFAULTS_DIR = Path(__file__).parent / "defaults"
DEFAULT_CONFIG = DEFAULTS_DIR / "factory.toml"
TASK_KINDS = ("plan", "code")
ROLE_KINDS = ("doer", "reviewer")
TRIGGERS = ("manual", "auto")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Role:
    name: str
    kind: str
    works_on: tuple[str, ...]
    provider: str
    contract: str
    timeout_minutes: int


@dataclass(frozen=True)
class Config:
    base_dir: Path
    integration_branch: str
    core_contract: str
    max_attempts: int
    lease_minutes: int
    checks: str
    post_worktree: str
    review_diff_limit: int
    plan_to_code: str
    providers: dict[str, list[str]]
    roles: dict[str, Role]
    pool: dict[str, int]

    def contract_text(self, rel: str) -> str:
        return (self.base_dir / rel).read_text(encoding="utf-8")

    def referenced_files(self) -> list[str]:
        files = [self.core_contract] + [r.contract for r in self.roles.values()]
        return sorted(set(files))


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _safe_rel(path: str, what: str) -> str:
    p = PurePosixPath(path)
    _require(bool(path) and not p.is_absolute() and ".." not in p.parts, f"{what}: chemin relatif sans '..' attendu, reçu {path!r}")
    return path


def load(path: Path) -> Config:
    """Load and validate a config file. Contract paths are relative to its directory."""
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"configuration introuvable : {path}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} : TOML invalide : {e}") from e

    f = data.get("factory", {})
    providers_raw = data.get("providers", {})
    roles_raw = data.get("roles", {})

    providers: dict[str, list[str]] = {}
    for name, p in providers_raw.items():
        cmd = p.get("command")
        _require(isinstance(cmd, list) and cmd and all(isinstance(c, str) and c for c in cmd),
                 f"providers.{name}.command doit être une liste de chaînes non vide")
        providers[name] = list(cmd)

    roles: dict[str, Role] = {}
    for name, r in roles_raw.items():
        kind = r.get("kind")
        works_on = tuple(r.get("works_on", ()))
        provider = r.get("provider")
        _require(kind in ROLE_KINDS, f"roles.{name}.kind doit valoir {ROLE_KINDS}")
        _require(works_on and all(k in TASK_KINDS for k in works_on), f"roles.{name}.works_on doit être un sous-ensemble de {TASK_KINDS}")
        _require(provider in providers, f"roles.{name}.provider {provider!r} n'est pas déclaré dans [providers]")
        contract = _safe_rel(r.get("contract", ""), f"roles.{name}.contract")
        timeout = r.get("timeout_minutes", 60)
        _require(isinstance(timeout, int) and timeout > 0, f"roles.{name}.timeout_minutes doit être > 0")
        roles[name] = Role(name, kind, works_on, provider, contract, timeout)

    for kind in TASK_KINDS:
        _require(any(r.kind == "doer" and kind in r.works_on for r in roles.values()), f"aucun rôle doer ne traite les tâches {kind!r}")
        _require(any(r.kind == "reviewer" and kind in r.works_on for r in roles.values()), f"aucun rôle reviewer ne relit les tâches {kind!r}")

    pool = {k: v for k, v in data.get("pool", {}).items()}
    for name, n in pool.items():
        _require(name in roles, f"pool.{name} : rôle inconnu")
        _require(isinstance(n, int) and n >= 0, f"pool.{name} doit être un entier >= 0")

    trigger = data.get("transitions", {}).get("plan_to_code", "manual")
    _require(trigger in TRIGGERS, f"transitions.plan_to_code doit valoir {TRIGGERS}")

    cfg = Config(
        base_dir=path.parent,
        integration_branch=f.get("integration_branch", "factory/integration"),
        core_contract=_safe_rel(f.get("core_contract", "contracts/CORE.md"), "factory.core_contract"),
        max_attempts=f.get("max_attempts", 3),
        lease_minutes=f.get("lease_minutes", 120),
        checks=f.get("checks", ""),
        post_worktree=f.get("post_worktree", ""),
        review_diff_limit=f.get("review_diff_limit", 60000),
        plan_to_code=trigger,
        providers=providers,
        roles=roles,
        pool=pool,
    )
    _require(bool(cfg.integration_branch), "factory.integration_branch est vide")
    _require(isinstance(cfg.max_attempts, int) and cfg.max_attempts >= 1, "factory.max_attempts doit être >= 1")
    _require(isinstance(cfg.lease_minutes, int) and cfg.lease_minutes >= 1, "factory.lease_minutes doit être >= 1")
    for rel in cfg.referenced_files():
        _require((cfg.base_dir / rel).is_file(), f"fichier de contrat introuvable : {cfg.base_dir / rel}")
    return cfg


def freeze(source: Path, target_dir: Path) -> Config:
    """Validate `source`, copy it and every contract it references into `target_dir`."""
    cfg = load(source)
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target_dir / "config.toml")
    for rel in cfg.referenced_files():
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cfg.base_dir / rel, dest)
    return load(target_dir / "config.toml")
