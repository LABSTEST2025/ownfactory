"""`factory doctor`: is this machine fit for the run? Memory, swap, CPU, disk; the agent CLIs; the tools the
project commands call. Run before `up` (blocking findings stop it) and on demand; `--probe` also makes one
short real call per provider (it starts, it answers, credits and quota are there).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from factory import config

OK, WARN, FAIL = "ok", "warn", "fail"
ICONS = {OK: "✓", WARN: "⚠", FAIL: "✗"}

# Rough memory needs (MB), observed on a Node/Python project: one agent CLI, one `npm ci`/`uv sync`
# with a browser download, one run of the checks (tests, type checker, linters).
AGENT_MB = 500
INSTALL_MB = 1500
CHECK_MB = 800
MIN_DISK_GB, LOW_DISK_GB = 1, 5
PROBE_PROMPT = "This is a connectivity test. Reply with the single word OK and nothing else. Do not use any tool."
PROBE_TIMEOUT_S = 120

# Shell syntax around a command: skipped to reach the program (`if [ … ]`, `! cmd`, `{ cmd; }`).
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "(", ")", "fi", "done", "esac"}
# Builtins: the simple command needs no program.
BUILTINS = {"cd", "echo", "test", "true", "false", "export", "set", "unset", "[", "[[", "exit", "source", ".",
            "printf", "pwd", "read", "for", "case", "return", "shift", "local", "trap", "wait", "type", "ulimit",
            "break", "continue", "eval", "umask", "alias", ":"}
WRAPPERS = {"env", "exec", "command", "time", "nice", "nohup", "xvfb-run"}   # run the next word
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIRECTION = re.compile(r"^\d*(<|>|&>)")
COMMENT = re.compile(r"(^|\s)#.*$", re.M)


@dataclass(frozen=True)
class Finding:
    level: str
    topic: str
    message: str


def programs(command: str) -> list[str]:
    """Programs a shell command line runs (first word of each simple command, past keywords, assignments,
    redirections and wrappers). A heuristic: enough to catch a tool missing from the machine."""
    found: list[str] = []
    text = re.sub(r"\d*[<>]&\d*-?", " ", COMMENT.sub("", command))     # 2>&1, >&2: not a background `&`
    for segment in re.split(r"&&|\|\||[;|&\n]|\$\(|`", text):
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        i = 0
        while i < len(words):
            w = words[i].strip("()")
            if not w or w in KEYWORDS or ASSIGNMENT.match(w) or REDIRECTION.match(w):
                i += 2 if REDIRECTION.fullmatch(w) else 1    # a bare `>` is followed by its target
            elif w in WRAPPERS:
                i += 1
                while i < len(words) and (words[i].startswith("-") or words[i].replace(".", "").isdigit()):
                    i += 1       # options of the wrapper (`nice -n 5`)
            elif w == "timeout":
                i += 2 if i + 1 < len(words) and not words[i + 1].startswith("-") else 1
            else:
                if w not in BUILTINS and not w.startswith("$") and w not in found:
                    found.append(w)
                break
    return found


def _available(program: str, root: Path) -> bool:
    if "/" in program:
        return (root / program).exists() or Path(program).exists()
    return shutil.which(program) is not None


# ---- machine --------------------------------------------------------------------

def meminfo() -> dict[str, int] | None:
    """/proc/meminfo in MB (Linux); None elsewhere."""
    try:
        text = Path("/proc/meminfo").read_text()
    except OSError:
        return None
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) // 1024
    return out


def code_doers(cfg: config.Config) -> int:
    """Supervisors that write code: they install and run the checks, possibly all at once."""
    return sum(n for r, n in cfg.pool.items() if cfg.roles[r].kind == "doer" and "code" in cfg.roles[r].works_on) or 1


def memory_need(cfg: config.Config) -> tuple[int, str]:
    """Estimated peak memory of the run (MB) and how it was computed."""
    agents = sum(cfg.pool.values()) or len(cfg.roles)
    doers = code_doers(cfg)
    installs = (cfg.max_parallel_installs or doers) if cfg.post_worktree.strip() else 0
    checks = (cfg.max_parallel_checks or doers) if cfg.checks.strip() else 0
    need = agents * AGENT_MB + installs * INSTALL_MB + checks * CHECK_MB
    how = (f"{agents} agent(s) × {AGENT_MB / 1000:g} Go, {installs} installation(s) × {INSTALL_MB / 1000:g} Go, "
           f"{checks} check(s) × {CHECK_MB / 1000:g} Go")
    return need, how


def memory_warning(cfg: config.Config) -> str | None:
    """One line for `factory status` when the machine has less memory available than the run needs."""
    mem = meminfo()
    if not mem or "MemAvailable" not in mem:
        return None
    need, _ = memory_need(cfg)
    avail, swap = mem["MemAvailable"], mem.get("SwapFree", 0)
    if avail + swap // 2 >= need:
        return None
    return (f"mémoire disponible {avail / 1000:.1f} Go (swap libre {swap / 1000:.1f} Go) pour ~{need / 1000:.1f} Go "
            "estimés : installations et agents risquent d'être tués (`factory doctor`)")


def check_machine(cfg: config.Config, root: Path) -> list[Finding]:
    out = []
    cpus = os.cpu_count() or 1
    load = os.getloadavg()[1] if hasattr(os, "getloadavg") else 0.0
    coders = code_doers(cfg)
    level = WARN if load > cpus or coders > cpus else OK
    out.append(Finding(level, "machine", f"{cpus} processeur(s), charge moyenne {load:.1f} (5 min), {coders} superviseur(s) "
                                         "de code au [pool]" + (" : machine déjà chargée ou trop de coders pour les "
                                                                "processeurs (checks lents, timeouts)" if level == WARN else "")))
    mem = meminfo()
    if mem and "MemAvailable" in mem:
        need, how = memory_need(cfg)
        avail = mem["MemAvailable"]
        if avail >= need:
            out.append(Finding(OK, "machine", f"mémoire disponible {avail / 1000:.1f} Go pour ~{need / 1000:.1f} Go estimés"))
        else:
            out.append(Finding(WARN, "machine", f"mémoire disponible {avail / 1000:.1f} Go pour ~{need / 1000:.1f} Go "
                                                f"estimés ({how}) : réduire le [pool] ou max_parallel_*, fermer des "
                                                "programmes, ou ajouter du swap"))
        if mem.get("SwapTotal", 0) == 0:
            out.append(Finding(WARN, "machine", "aucun swap : un pic de mémoire tue un processus au lieu de ralentir "
                                                "(ex. `fallocate -l 4G /swapfile && mkswap /swapfile && swapon /swapfile`)"))
    else:
        out.append(Finding(OK, "machine", "mémoire non mesurée (pas de /proc/meminfo)"))
    free_gb = shutil.disk_usage(root).free / 1e9
    level = FAIL if free_gb < MIN_DISK_GB else WARN if free_gb < LOW_DISK_GB else OK
    out.append(Finding(level, "machine", f"disque : {free_gb:.1f} Go libres"
                       + (" (chaque worktree reçoit ses dépendances : node_modules, .venv…)" if level != OK else "")))
    return out


# ---- providers --------------------------------------------------------------------

def used_providers(cfg: config.Config) -> dict[str, list[str]]:
    """Provider -> roles of the [pool] (every role when the pool is empty) that use it."""
    roles = [r for r, n in cfg.pool.items() if n > 0] or list(cfg.roles)
    out: dict[str, list[str]] = {}
    for r in roles:
        out.setdefault(cfg.roles[r].provider, []).append(r)
    if cfg.audit.enabled:
        out.setdefault(cfg.roles[cfg.audit.role].provider, [])
    return out


def _version(program: str) -> str:
    try:
        p = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return "version inconnue"
    line = next((l.strip() for l in (p.stdout + p.stderr).splitlines() if l.strip()), "")
    return line[:60] or "version inconnue"


def probe(cfg: config.Config, provider: str) -> Finding:
    """One short real call: the CLI starts, answers, and its provider does not refuse (quota, credits)."""
    from factory import supervisor     # late import: supervisor imports much of the package
    env = config.scrub_env(dict(os.environ), cfg.secret_env, cfg.env_allow.get(provider, ()))
    with tempfile.TemporaryDirectory(prefix="factory-probe-") as tmp:
        env["PWD"] = tmp
        start = time.monotonic()
        try:
            code, out, err = supervisor.run_group(cfg.providers[provider], Path(tmp), env, PROBE_TIMEOUT_S,
                                                  input=PROBE_PROMPT)
        except OSError as e:
            return Finding(FAIL, "providers", f"{provider} : appel de test impossible : {e}")
        elapsed = time.monotonic() - start
        log = Path(tmp) / "probe.log"
        log.write_text(f"=== OUTPUT ===\n{out}\n{err}", encoding="utf-8")
        if code is None:
            return Finding(FAIL, "providers", f"{provider} : pas de réponse en {PROBE_TIMEOUT_S} s")
        limit = supervisor.rate_limit_message(log)
        if limit:
            return Finding(FAIL, "providers", f"{provider} : refusé par le fournisseur — {limit}")
        why = supervisor.start_failure(log, elapsed)
        if why or code != 0:
            tail = " ".join((out + err).strip().splitlines()[-2:])[:200]
            return Finding(FAIL, "providers", f"{provider} : appel de test en échec (code {code}) — {why or tail}")
        level = OK if "ok" in out.lower() else WARN
        return Finding(level, "providers", f"{provider} : appel de test réussi en {elapsed:.0f} s"
                       + ("" if level == OK else f", réponse inattendue : {out.strip()[:80]!r}"))


def check_providers(cfg: config.Config, do_probe: bool) -> list[Finding]:
    out = []
    for provider, roles in used_providers(cfg).items():
        program = cfg.providers[provider][0]
        who = f" (rôles {', '.join(roles)})" if roles else " (audit)"
        if shutil.which(program) is None and not Path(program).exists():
            out.append(Finding(FAIL, "providers", f"{provider}{who} : CLI `{program}` introuvable"))
            continue
        out.append(Finding(OK, "providers", f"{provider}{who} : `{program}` — {_version(program)}"))
        if not cfg.deny_read_args.get(provider) and not (cfg.adapters or {}).get(provider):
            out.append(Finding(WARN, "providers", f"{provider} : rien n'empêche ses agents de lire le .env du projet "
                                                  "(ni deny_read_args, ni adapter) ; configurez-le dans la CLI"))
        if do_probe:
            out.append(probe(cfg, provider))
    return out


# ---- tools of the project commands ------------------------------------------------

def check_tools(cfg: config.Config, root: Path) -> list[Finding]:
    commands: list[tuple[str, str, str]] = [   # (what, command, level when a program is missing)
        ("checks", cfg.checks, FAIL), ("integration_checks", cfg.integration_checks, FAIL),
        ("final_checks", cfg.final_checks, FAIL), ("format", cfg.format, WARN), ("post_worktree", cfg.post_worktree, FAIL),
    ]
    for role in cfg.roles.values():
        for kind, cmds in role.inputs:
            commands += [(f"roles.{role.name}.inputs.{kind}", c, WARN) for c in cmds]
    if cfg.audit.enabled:
        commands += [("security_audit.inputs", c, WARN) for c in cfg.audit.inputs]
        commands += [("security_audit.validate", c, WARN) for c in cfg.audit.validate]
    out = []
    for what, command, level in commands:
        if not command.strip():
            continue
        progs = programs(command)
        missing = [p for p in progs if not _available(p, root)]
        if missing:
            out.append(Finding(level, "outils", f"{what} : introuvable(s) : {', '.join(missing)} — `{command[:80]}`"))
        else:
            out.append(Finding(OK, "outils", f"{what} : {', '.join(progs) or '(rien à vérifier)'}"))
    return out


def run(cfg: config.Config, root: Path, do_probe: bool = False) -> list[Finding]:
    return check_machine(cfg, root) + check_providers(cfg, do_probe) + check_tools(cfg, root)


TOPICS = {"machine": "Machine", "providers": "Providers (CLI des agents)", "outils": "Outils des commandes du projet"}


def report(findings: list[Finding], only_problems: bool = False) -> str:
    lines = []
    for topic, title in TOPICS.items():
        items = [f for f in findings if f.topic == topic and (f.level != OK or not only_problems)]
        if items:
            lines.append(title)
            lines += [f"  {ICONS[f.level]} {f.message}" for f in items]
    fails = sum(f.level == FAIL for f in findings)
    warns = sum(f.level == WARN for f in findings)
    lines.append(f"Résultat : {fails} erreur(s) bloquante(s), {warns} avertissement(s)")
    return "\n".join(lines)


def exit_code(findings: list[Finding]) -> int:
    return 2 if any(f.level == FAIL for f in findings) else 1 if any(f.level == WARN for f in findings) else 0
