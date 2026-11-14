"""Pipeline configuration: loading, validation, freezing into the project."""

from __future__ import annotations

import fnmatch
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

DEFAULTS_DIR = Path(__file__).parent / "defaults"
DEFAULT_CONFIG = DEFAULTS_DIR / "factory.toml"
BUILTIN_KINDS = ("plan", "code")
PHASE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,20}$")
ROLE_KINDS = ("doer", "reviewer")
TRIGGERS = ("manual", "auto")
SUPPRESSION_MODES = ("review", "reject", "off")
# Environment variables that hold secrets: never handed to agents nor to the checks (which run code
# written by agents). A provider keeps the ones its own CLI needs (`env_allow`).
DEFAULT_SECRET_ENV = ["*_API_KEY", "*_API_KEYS", "*_TOKEN", "*_SECRET", "*_SECRET_*", "*_PASSWORD", "*_CREDENTIALS",
                      "AWS_*", "OPENROUTER_*", "ANTHROPIC_*", "OPENAI_*", "GEMINI_*", "GOOGLE_API_*"]
# Protected whatever the config says: the project's secrets file (factory/envfile.py).
ALWAYS_PROTECTED = (".env",)


def scrub_env(env: dict[str, str], deny: tuple[str, ...] | list[str],
              allow: tuple[str, ...] | list[str] = ()) -> dict[str, str]:
    """`env` without the variables matching a `deny` pattern, except those matching an `allow` one."""
    def hit(name: str, patterns) -> bool:
        return any(fnmatch.fnmatchcase(name.upper(), p.upper()) for p in patterns)
    return {k: v for k, v in env.items() if not hit(k, deny) or hit(k, allow)}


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
    skills: tuple[str, ...] = ()    # skill folders (each with a SKILL.md), relative to the config
    # reviewer only: commands run by the supervisor before the review, per task kind; their output is
    # shown to the reviewer ({base} = integration branch). They get only the secrets in inputs_env_allow.
    inputs: tuple[tuple[str, tuple[str, ...]], ...] = ()
    inputs_env_allow: tuple[str, ...] = ()

    def inputs_for(self, kind: str) -> tuple[str, ...]:
        return dict(self.inputs).get(kind, ())


@dataclass(frozen=True)
class Phase:
    """Upstream phase (BMAD-style): one task producing one reviewed document before the plan."""
    name: str
    artifact: str       # document the phase must write, under [pipeline] docs_dir
    gate: str           # "manual": a human runs `factory proceed <phase>`; "auto": next step starts on merge
    desc: str
    done_when: str
    required_markers: tuple[str, ...] = ()   # `<!-- factory:<name> -->` the document must contain


AUDIT_PROFILES = ("quick", "standard", "deep")


@dataclass(frozen=True)
class Audit:
    """Final security audit: once everything is merged and the final checks pass, the `role` runs the
    security-audit skill in full audit mode on the integration branch; a human then triages the result."""
    enabled: bool = False
    role: str = "security-auditor"
    contract: str = "contracts/security-audit.md"
    profile: str = "quick"
    budget: int = 0                     # max agent invocations of the audit (0: the skill's own plan)
    timeout_minutes: int = 240
    inputs: tuple[str, ...] = ()        # tool commands run by the supervisor first (semgrep, gitleaks, ocr scan…)
    inputs_env_allow: tuple[str, ...] = ()
    validate: tuple[str, ...] = ()      # commands checking the report ({out}: report dir, {config}: frozen config dir)


@dataclass(frozen=True)
class Config:
    base_dir: Path
    integration_branch: str
    core_contract: str
    max_attempts: int
    lease_minutes: int
    checks: str
    integration_checks: str     # after each code merge, in the integration worktree ("" = off)
    final_checks: str           # once every task is merged, before the goal counts as done ("" = off)
    format: str                 # applied by the supervisor before committing a code task ("" = off)
    protected: tuple[str, ...]  # check configuration a task may only change if the plan allows it
    suppressions: str           # added noqa/ts-ignore/skip…: "review" (reviewer demands a reason), "reject", "off"
    rate_limit_pause_minutes: int   # provider pause after a limit, when the CLI announces no reset time
    post_worktree: str
    keep_merged_worktrees: bool     # False: a task's worktree is removed once merged (its branch stays)
    review_diff_limit: int
    plan_to_code: str
    docs_dir: str
    phases: dict[str, Phase]    # declaration order = pipeline order
    providers: dict[str, list[str]]
    env_allow: dict[str, tuple[str, ...]]   # provider -> secret variables its CLI needs
    secret_env: tuple[str, ...]             # variables removed from the agents' and checks' environment
    skills_flags: dict[str, str]    # provider -> CLI flag that loads one skill folder (e.g. --plugin-dir)
    deny_read_args: dict[str, tuple[str, ...]]   # provider -> args forbidding to read the .env ({path})
    roles: dict[str, Role]
    reviews: dict[str, tuple[str, ...]]   # task kind -> reviewer roles that must approve, in order
    skills_setup: dict[str, str]    # skill folder -> install command, run by `init` in the frozen copy
    pool: dict[str, int]
    audit: Audit = Audit()
    # machine resources shared by every supervisor of the run (files under .factory/slots/)
    max_parallel_installs: int = 1      # post_worktree runs at once (0: no limit)
    max_parallel_checks: int = 0        # checks / integration / final checks at once (0: no limit)
    post_worktree_inputs: tuple[str, ...] = ()   # files whose change makes the integration reinstall (globs)
    port_base: int = 20000              # FACTORY_PORT_BASE = port_base + port_span × FACTORY_SLOT
    port_span: int = 100
    resume_args: dict[str, tuple[str, ...]] = None   # provider -> args continuing the agent's last session
    adapters: dict[str, str] = None     # provider -> adapter generating its configuration ("opencode")

    def contract_text(self, rel: str) -> str:
        return (self.base_dir / rel).read_text(encoding="utf-8")

    @property
    def task_kinds(self) -> tuple[str, ...]:
        return (*self.phases, *BUILTIN_KINDS)

    def gate(self, kind: str) -> str:
        return self.plan_to_code if kind == "plan" else self.phases[kind].gate

    def select_phases(self, names: list[str] | None) -> list[Phase]:
        """Phases of one run: all declared ones by default, else the named subset in pipeline order."""
        if names is None:
            return list(self.phases.values())
        unknown = [n for n in names if n not in self.phases]
        _require(not unknown, f"phase(s) inconnue(s) : {', '.join(unknown)} (déclarées : {', '.join(self.phases) or 'aucune'})")
        return [ph for name, ph in self.phases.items() if name in names]

    def referenced_files(self) -> list[str]:
        files = [self.core_contract] + [r.contract for r in self.roles.values()]
        if self.audit.enabled:
            files.append(self.audit.contract)
        return sorted(set(files))

    def referenced_dirs(self) -> list[str]:
        return sorted({s for r in self.roles.values() for s in r.skills})

    def agent_command(self, role: Role, root: Path | None = None) -> list[str]:
        """Provider command for a role, with one skills flag per skill folder (absolute paths) and,
        when the project `root` has a .env, the provider's arguments forbidding to read it."""
        from factory import envfile
        cmd = list(self.providers[role.provider])
        if (self.adapters or {}).get(role.provider) == "opencode":
            from factory import adapters
            return adapters.opencode_command(cmd, role.name)   # skills and .env rules: its config dir
        for rel in role.skills:
            cmd += [self.skills_flags[role.provider], str((self.base_dir / rel).resolve())]
        if root is not None:
            cmd += envfile.deny_args(self.deny_read_args.get(role.provider, ()), root)
        return cmd


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _safe_rel(path: str, what: str) -> str:
    p = PurePosixPath(path)
    _require(bool(path) and not p.is_absolute() and ".." not in p.parts, f"{what}: chemin relatif sans '..' attendu, reçu {path!r}")
    return path


def _str_list(v: object, what: str) -> tuple[str, ...]:
    _require(isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v), f"{what} doit être une liste de chaînes non vides")
    return tuple(x.strip() for x in v)


def _load_audit(raw: object, roles: dict[str, Role]) -> Audit:
    if raw is None:
        return Audit()
    _require(isinstance(raw, dict), "[security_audit] doit être une table")
    known = {"enabled", "role", "contract", "profile", "budget", "timeout_minutes", "inputs", "inputs_env_allow", "validate"}
    unknown = sorted(set(raw) - known)
    _require(not unknown, f"security_audit : clé(s) inconnue(s) : {', '.join(unknown)}")
    a = Audit(
        enabled=raw.get("enabled", True),
        role=raw.get("role", Audit.role),
        contract=_safe_rel(raw.get("contract", Audit.contract), "security_audit.contract"),
        profile=raw.get("profile", Audit.profile),
        budget=raw.get("budget", 0),
        timeout_minutes=raw.get("timeout_minutes", Audit.timeout_minutes),
        inputs=_str_list(raw.get("inputs", []), "security_audit.inputs"),
        inputs_env_allow=_str_list(raw.get("inputs_env_allow", []), "security_audit.inputs_env_allow"),
        validate=_str_list(raw.get("validate", []), "security_audit.validate"),
    )
    _require(isinstance(a.enabled, bool), "security_audit.enabled doit valoir true ou false")
    _require(a.profile in AUDIT_PROFILES, f"security_audit.profile doit valoir {AUDIT_PROFILES}")
    _require(isinstance(a.budget, int) and a.budget >= 0, "security_audit.budget doit être un entier >= 0")
    _require(isinstance(a.timeout_minutes, int) and a.timeout_minutes >= 1, "security_audit.timeout_minutes doit être >= 1")
    if a.enabled:
        _require(a.role in roles, f"security_audit.role : rôle inconnu {a.role!r}")
    return a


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
    skills_flags: dict[str, str] = {}
    env_allow: dict[str, tuple[str, ...]] = {}
    deny_read_args: dict[str, tuple[str, ...]] = {}
    resume_args: dict[str, tuple[str, ...]] = {}
    adapters: dict[str, str] = {}
    for name, p in providers_raw.items():
        cmd = p.get("command")
        _require(isinstance(cmd, list) and cmd and all(isinstance(c, str) and c for c in cmd),
                 f"providers.{name}.command doit être une liste de chaînes non vide")
        providers[name] = list(cmd)
        allow = p.get("env_allow", [])
        _require(isinstance(allow, list) and all(isinstance(a, str) and a for a in allow),
                 f"providers.{name}.env_allow doit être une liste de noms ou motifs de variables")
        env_allow[name] = tuple(allow)
        deny = p.get("deny_read_args", [])
        _require(isinstance(deny, list) and all(isinstance(a, str) and a for a in deny)
                 and (not deny or any("{path}" in a for a in deny)),
                 f"providers.{name}.deny_read_args doit être une liste d'arguments contenant {{path}}")
        deny_read_args[name] = tuple(deny)
        resume = p.get("resume_args", [])
        _require(isinstance(resume, list) and all(isinstance(a, str) and a for a in resume),
                 f"providers.{name}.resume_args doit être une liste d'arguments, ex. [\"--continue\"]")
        resume_args[name] = tuple(resume)
        adapter = p.get("adapter")
        if adapter is not None:
            from factory.adapters import ADAPTERS
            _require(adapter in ADAPTERS, f"providers.{name}.adapter doit valoir {ADAPTERS}")
            adapters[name] = adapter
        flag = p.get("skills_flag")
        if flag is not None:
            _require(isinstance(flag, str) and flag.startswith("-"), f"providers.{name}.skills_flag doit être une option, ex. \"--plugin-dir\"")
            skills_flags[name] = flag

    pipeline = data.get("pipeline", {})
    docs_dir = _safe_rel(pipeline.get("docs_dir", "docs/factory"), "pipeline.docs_dir").rstrip("/")
    phases: dict[str, Phase] = {}
    for name, ph in data.get("phases", {}).items():
        _require(bool(PHASE_NAME.match(name)) and name not in BUILTIN_KINDS,
                 f"phases.{name} : nom invalide ({PHASE_NAME.pattern}, hors {BUILTIN_KINDS})")
        artifact = _safe_rel(ph.get("artifact", ""), f"phases.{name}.artifact")
        _require(PurePosixPath(artifact).is_relative_to(docs_dir),
                 f"phases.{name}.artifact doit être sous pipeline.docs_dir ({docs_dir})")
        gate = ph.get("gate", "manual")
        _require(gate in TRIGGERS, f"phases.{name}.gate doit valoir {TRIGGERS}")
        texts = {k: ph.get(k) for k in ("desc", "done_when")}
        for k, v in texts.items():
            _require(isinstance(v, str) and bool(v.strip()), f"phases.{name}.{k} doit être un texte non vide")
        markers = ph.get("required_markers", [])
        _require(isinstance(markers, list) and all(isinstance(m, str) and PHASE_NAME.match(m) for m in markers),
                 f"phases.{name}.required_markers doit être une liste de noms ({PHASE_NAME.pattern})")
        phases[name] = Phase(name, artifact, gate, texts["desc"].strip(), texts["done_when"].strip(), tuple(markers))
    task_kinds = (*phases, *BUILTIN_KINDS)

    roles: dict[str, Role] = {}
    for name, r in roles_raw.items():
        kind = r.get("kind")
        works_on = tuple(r.get("works_on", ()))
        provider = r.get("provider")
        _require(kind in ROLE_KINDS, f"roles.{name}.kind doit valoir {ROLE_KINDS}")
        _require(works_on and all(k in task_kinds for k in works_on), f"roles.{name}.works_on doit être un sous-ensemble de {task_kinds}")
        _require(provider in providers, f"roles.{name}.provider {provider!r} n'est pas déclaré dans [providers]")
        contract = _safe_rel(r.get("contract", ""), f"roles.{name}.contract")
        timeout = r.get("timeout_minutes", 60)
        _require(isinstance(timeout, int) and timeout > 0, f"roles.{name}.timeout_minutes doit être > 0")
        skills = r.get("skills", [])
        _require(isinstance(skills, list) and all(isinstance(x, str) for x in skills),
                 f"roles.{name}.skills doit être une liste de dossiers")
        skills = tuple(_safe_rel(x.rstrip("/"), f"roles.{name}.skills") for x in skills)
        _require(not skills or provider in skills_flags or provider in adapters,
                 f"roles.{name}.skills : le provider {provider!r} n'a ni skills_flag ni adapter (il ne sait pas "
                 "charger de skill)")
        inputs_raw = r.get("inputs", {})
        _require(isinstance(inputs_raw, dict), f"roles.{name}.inputs doit associer un type de tâche à des commandes")
        _require(not inputs_raw or kind == "reviewer", f"roles.{name}.inputs : réservé aux rôles reviewer")
        for k, cmds in inputs_raw.items():
            _require(k in works_on, f"roles.{name}.inputs.{k} : le rôle ne relit pas les tâches {k!r}")
            _require(isinstance(cmds, list) and all(isinstance(c, str) and c.strip() for c in cmds),
                     f"roles.{name}.inputs.{k} doit être une liste de commandes")
        inputs = tuple((k, tuple(v)) for k, v in inputs_raw.items())
        in_allow = r.get("inputs_env_allow", [])
        _require(isinstance(in_allow, list) and all(isinstance(a, str) and a for a in in_allow),
                 f"roles.{name}.inputs_env_allow doit être une liste de noms ou motifs de variables")
        roles[name] = Role(name, kind, works_on, provider, contract, timeout, skills, inputs, tuple(in_allow))

    for kind in task_kinds:
        _require(any(r.kind == "doer" and kind in r.works_on for r in roles.values()), f"aucun rôle doer ne traite les tâches {kind!r}")
        _require(any(r.kind == "reviewer" and kind in r.works_on for r in roles.values()), f"aucun rôle reviewer ne relit les tâches {kind!r}")

    reviews_raw = data.get("reviews", {})
    _require(isinstance(reviews_raw, dict), "[reviews] doit associer un type de tâche à une liste de rôles reviewer")
    reviews: dict[str, tuple[str, ...]] = {}
    for kind in task_kinds:
        covering = [r.name for r in roles.values() if r.kind == "reviewer" and kind in r.works_on]
        chain = reviews_raw.get(kind, covering)
        _require(isinstance(chain, list) and chain and all(isinstance(c, str) for c in chain)
                 and len(set(chain)) == len(chain), f"reviews.{kind} doit être une liste non vide de rôles distincts")
        for name in chain:
            _require(name in covering, f"reviews.{kind} : {name!r} n'est pas un rôle reviewer qui relit les tâches {kind!r}")
        reviews[kind] = tuple(chain)
    unknown = set(reviews_raw) - set(task_kinds)
    _require(not unknown, f"[reviews] : type(s) de tâche inconnu(s) : {', '.join(sorted(unknown))}")

    skills_setup = data.get("skills_setup", {})
    used = {s for r in roles.values() for s in r.skills}
    for rel, cmd in skills_setup.items():
        _require(rel.rstrip("/") in used, f"skills_setup.{rel!r} : aucun rôle n'utilise ce skill")
        _require(isinstance(cmd, str) and bool(cmd.strip()), f"skills_setup.{rel!r} doit être une commande non vide")
    skills_setup = {rel.rstrip("/"): cmd for rel, cmd in skills_setup.items()}

    pool = {k: v for k, v in data.get("pool", {}).items()}
    for name, n in pool.items():
        _require(name in roles, f"pool.{name} : rôle inconnu")
        _require(isinstance(n, int) and n >= 0, f"pool.{name} doit être un entier >= 0")

    audit = _load_audit(data.get("security_audit"), roles)

    secret_env = f.get("secret_env", DEFAULT_SECRET_ENV)
    _require(isinstance(secret_env, list) and all(isinstance(x, str) and x for x in secret_env),
             "factory.secret_env doit être une liste de noms ou motifs de variables")
    secret_env = tuple(secret_env)
    protected = f.get("protected", [])
    _require(isinstance(protected, list) and all(isinstance(x, str) and x.strip() for x in protected),
             "factory.protected doit être une liste de chemins ou motifs")
    protected = tuple(dict.fromkeys([x.strip() for x in protected] + list(ALWAYS_PROTECTED)))
    suppressions = f.get("suppressions", "review")
    _require(suppressions in SUPPRESSION_MODES, f"factory.suppressions doit valoir {SUPPRESSION_MODES}")

    trigger = data.get("transitions", {}).get("plan_to_code", "manual")
    _require(trigger in TRIGGERS, f"transitions.plan_to_code doit valoir {TRIGGERS}")

    cfg = Config(
        base_dir=path.parent,
        integration_branch=f.get("integration_branch", "factory/integration"),
        core_contract=_safe_rel(f.get("core_contract", "contracts/CORE.md"), "factory.core_contract"),
        max_attempts=f.get("max_attempts", 3),
        lease_minutes=f.get("lease_minutes", 120),
        checks=f.get("checks", ""),
        integration_checks=f.get("integration_checks", f.get("checks", "")),
        final_checks=f.get("final_checks", ""),
        format=f.get("format", ""),
        protected=protected,
        suppressions=suppressions,
        rate_limit_pause_minutes=f.get("rate_limit_pause_minutes", 15),
        post_worktree=f.get("post_worktree", ""),
        keep_merged_worktrees=f.get("keep_merged_worktrees", False),
        review_diff_limit=f.get("review_diff_limit", 60000),
        plan_to_code=trigger,
        docs_dir=docs_dir,
        phases=phases,
        providers=providers,
        env_allow=env_allow,
        secret_env=secret_env,
        skills_flags=skills_flags,
        deny_read_args=deny_read_args,
        roles=roles,
        reviews=reviews,
        skills_setup=skills_setup,
        pool=pool,
        audit=audit,
        max_parallel_installs=f.get("max_parallel_installs", 1),
        max_parallel_checks=f.get("max_parallel_checks", 0),
        post_worktree_inputs=_str_list(f.get("post_worktree_inputs", []), "factory.post_worktree_inputs"),
        port_base=f.get("port_base", 20000),
        port_span=f.get("port_span", 100),
        resume_args=resume_args,
        adapters=adapters,
    )
    for key in ("max_parallel_installs", "max_parallel_checks"):
        v = getattr(cfg, key)
        _require(isinstance(v, int) and not isinstance(v, bool) and v >= 0, f"factory.{key} doit être un entier >= 0")
    _require(isinstance(cfg.port_base, int) and 1024 <= cfg.port_base <= 60000, "factory.port_base doit être entre 1024 et 60000")
    _require(isinstance(cfg.port_span, int) and cfg.port_span >= 1, "factory.port_span doit être >= 1")
    _require(bool(cfg.integration_branch), "factory.integration_branch est vide")
    _require(isinstance(cfg.keep_merged_worktrees, bool), "factory.keep_merged_worktrees doit valoir true ou false")
    _require(isinstance(cfg.max_attempts, int) and cfg.max_attempts >= 1, "factory.max_attempts doit être >= 1")
    _require(isinstance(cfg.lease_minutes, int) and cfg.lease_minutes >= 1, "factory.lease_minutes doit être >= 1")
    _require(isinstance(cfg.rate_limit_pause_minutes, int) and cfg.rate_limit_pause_minutes >= 1,
             "factory.rate_limit_pause_minutes doit être >= 1")
    for rel in cfg.referenced_files():
        _require((cfg.base_dir / rel).is_file(), f"fichier de contrat introuvable : {cfg.base_dir / rel}")
    for rel in cfg.referenced_dirs():
        _require((cfg.base_dir / rel / "SKILL.md").is_file(), f"skill introuvable (pas de SKILL.md) : {cfg.base_dir / rel}")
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
    for rel in cfg.referenced_dirs():
        dest = target_dir / rel
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(cfg.base_dir / rel, dest, ignore=shutil.ignore_patterns(".git", "node_modules"))
    return load(target_dir / "config.toml")
