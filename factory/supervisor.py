"""Deterministic supervisor: one process per agent, wraps one role.

Loop: release expired leases -> claim a task -> run the agent CLI in the task's
worktree -> validate its result file -> commit / run checks / merge -> update state.
The agent never writes state or git history; the supervisor does, under rules
it enforces in code.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import os
import shlex
import shutil
import re
import signal
import subprocess
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from factory import adapters, config, envfile, errors, gitops, presence, prompts, results, slots, tasks
from factory.layout import SCRATCH_DIRNAME, Layout
from factory.state import Blackboard, file_lock


class ProviderUnavailable(Exception):
    pass


class Stopping(BaseException):
    """Raised by the signal handler: unwinds whatever the supervisor was doing (not an `Exception`, so that
    the crash handlers do not count it against the task)."""


class TaskRestart(BaseException):
    """SIGUSR1 (`factory note --restart`): stop the agent and hand its task back without counting the attempt;
    the supervisor goes on (and usually takes the task again, with the human's note)."""


STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
RESTART_SIGNAL = signal.SIGUSR1
AGENT_GRACE_S = 10     # an agent CLI asked to stop gets this long to exit before SIGKILL


# Last lines of an agent CLI that stopped because of its provider, not because of the task.
RATE_LIMIT = re.compile(r"hit your .{0,40}limit|usage limit|rate.?limit|too many requests|\b429\b|overloaded|"
                        r"quota (exceeded|reached)|insufficient.{0,20}(credit|quota)|"
                        r"requires more credits|can only afford|add more credits|\b402\b", re.I)


def rate_limit_message(log_path: Path | None, tail: int = 8) -> str | None:
    """The agent's output line that says it hit a provider limit, if its last lines contain one."""
    if not log_path or not log_path.exists():
        return None
    text = log_path.read_text(encoding="utf-8", errors="replace")
    output = errors.strip_ansi(text.split("=== OUTPUT ===", 1)[-1])
    for line in reversed([l for l in output.splitlines() if l.strip()][-tail:]):
        if RATE_LIMIT.search(line):
            return line.strip()[:300]
    return None


# When the provider says it: "Resets at 2026-11-13T13:30:00.000Z", or "resets 1:30pm (UTC)".
RESET_ISO = re.compile(r"resets? at (\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)", re.I)
RESET_CLOCK = re.compile(r"resets? (?:at )?(\d{1,2})(?::(\d\d))?\s*(am|pm)?\s*\(([^)]+)\)", re.I)
MAX_PAUSE = timedelta(hours=12)   # an announced reset further away (weekly limit, misread) is re-tried after this


def provider_reset_at(line: str, now: datetime) -> datetime | None:
    """The reset time announced in a provider-limit message, if it gives one."""
    if m := RESET_ISO.search(line):
        try:
            at = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            return None
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    if m := RESET_CLOCK.search(line):
        hour, minute, ampm, zone = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4).strip()
        if ampm:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if ampm == "pm" else 0)
        if hour > 23 or minute > 59:
            return None
        try:
            tz = timezone.utc if zone.upper() in ("UTC", "GMT") else ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            return None
        local_now = now.astimezone(tz)
        at = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return at if at > local_now else at + timedelta(days=1)
    return None


def pause_end(line: str, now: datetime, default_minutes: int) -> datetime:
    """Until when to pause a provider after `line`: its announced reset (+1 min), else the default pause."""
    reset = provider_reset_at(line, now)
    if reset is None or reset <= now:
        return now + timedelta(minutes=default_minutes)
    return min(reset + timedelta(minutes=1), now + MAX_PAUSE)


# A command that failed because the machine ran out of something (memory, disk, time), not because of the task.
RESOURCE_FAILURE = re.compile(r"^timeout après|tuée par SIGKILL|\bKilled\b|out of memory|ENOMEM|Cannot allocate memory|"
                              r"No space left on device|ENOSPC", re.I | re.M)
# An agent CLI that never started working (overloaded machine, local server not up).
START_FAILURE = re.compile(r"did not start within|failed to start|ECONNREFUSED|spawn \S+ ENOENT|"
                           r"did not finish activating|ServiceUnavailableError|"
                           r"could not connect to (the )?(server|daemon)", re.I)
QUIET_START_S = 60       # a CLI that exits this fast without a word and without result never worked
LOCAL_PAUSE_S = 300      # a supervisor whose environment failed waits this long before claiming again
# Dependency manifests and lockfiles whose change makes the integration run post_worktree again
# (when [factory] post_worktree_inputs is empty).
DEFAULT_DEP_FILES = ("package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
                     "bun.lockb", "pyproject.toml", "uv.lock", "poetry.lock", "Pipfile.lock", "requirements*.txt",
                     "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock")


def _agent_output(log_path: Path | None) -> str:
    if not log_path or not log_path.exists():
        return ""
    text = log_path.read_text(encoding="utf-8", errors="replace")
    return errors.strip_ansi(text.split("=== OUTPUT ===", 1)[-1])


def start_failure(log_path: Path | None, elapsed_s: float, tail: int = 8) -> str | None:
    """Why the agent CLI never started (its message, or a silent exit within seconds), if that is the case."""
    output = _agent_output(log_path)
    lines = [l for l in output.splitlines() if l.strip()]
    for line in reversed(lines[-tail:]):
        if START_FAILURE.search(line):
            return line.strip()[:300]
    if not lines and elapsed_s < QUIET_START_S:
        return f"la CLI s'est arrêtée au bout de {elapsed_s:.0f} s sans rien écrire"
    return None


def kill_group(proc: subprocess.Popen, grace_s: float = 0) -> None:
    """Stop a process started with start_new_session and everything it spawned (npm, browsers, servers)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM if grace_s else signal.SIGKILL)
    if grace_s:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=grace_s)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)       # what ignored SIGTERM, or outlived the group leader
    proc.wait()


def run_group(argv: list[str], cwd: Path, env: dict[str, str] | None, timeout_s: float,
              input: str | None = None) -> tuple[int | None, str, str]:
    """Run a command in its own process group: on timeout, or when the supervisor stops, the whole group is
    killed (killing bash alone leaves its children running, and holding the output pipe open).
    Returns (exit code, or None on timeout; stdout; stderr)."""
    # stdin=DEVNULL: an interactive prompt (e.g. `npx` asking to install a missing package) must fail
    # at once, not wait on the supervisor's terminal until the timeout.
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(input, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:     # a process that left the group still holds the pipe
            out, err = "", ""
        return None, out or "", err or ""
    except BaseException:
        kill_group(proc, grace_s=5)
        raise
    return proc.returncode, out, err


def run_shell(command: str, cwd: Path, timeout_s: int = 1800, env: dict[str, str] | None = None) -> tuple[bool, str]:
    code, out, err = run_group(["bash", "-c", command], cwd, env, timeout_s)
    if code is None:
        return False, f"timeout après {timeout_s}s : {command}"
    lines = (out + err).strip().splitlines()
    if code in (-signal.SIGKILL, 128 + signal.SIGKILL):
        lines.append(f"[commande tuée par SIGKILL (code {code}) : mémoire saturée ?]")
    elif code < 0:
        lines.append(f"[commande tuée par le signal {-code}]")
    return code == 0, "\n".join(lines[-60:])


class Supervisor:
    def __init__(self, root: Path, role_name: str, agent_id: str, log: Callable[[str], None] = print):
        self.lay = Layout(Path(root))
        self._cfg_stamp = self._config_stamp()
        self.cfg = config.load(self.lay.config)
        envfile.load(self.lay.root)   # project secrets, for the supervisor itself (scrubbed for agents)
        if role_name not in self.cfg.roles:
            raise config.ConfigError(f"rôle inconnu : {role_name} (connus : {', '.join(self.cfg.roles)})")
        self.role = self.cfg.roles[role_name]
        self.agent_id = agent_id
        self.bb = Blackboard(self.lay.state)
        self._log = log
        self._current: tuple[str, str] | None = None   # (task id, status we hold it in), for crash recovery
        self._task: dict | None = None
        self._agent_log: Path | None = None
        self.crashed = False
        self.rate_limited = False
        self._announced_pause: datetime | None = None
        self._integration_env_pause: float = 0.0   # monotonic time until which merges wait (broken environment)
        self._presence: presence.Presence | None = None
        self._doing: list[tuple[str, str | None, str]] = []   # activity stack (what, task, since), shown by status
        self._old_handlers: dict[int, object] = {}
        self._stop_signal: str | None = None    # set by the first stop signal
        self._busy = 0                          # > 0 while processing a finished agent's result: a first signal waits
        self._agent_running = False
        self._releasing = False
        self._agent_elapsed = 0.0
        self._port_slot: slots.Slot | None = None
        self._local_pause = 0.0          # monotonic time before which this supervisor claims nothing
        self._start_failures = 0         # consecutive agent runs that never started

    # ---- lifecycle: registry, signals, recovery -----------------------------

    def start(self) -> None:
        """Become the only live supervisor with this id, stop cleanly on SIGTERM/SIGHUP/SIGINT, and take over
        what a previous holder of the id left behind (its agent still running, its claimed tasks)."""
        if self._presence:
            return
        pres = presence.Presence(self.lay.agents, self.agent_id, self.role.name)
        previous = pres.acquire()
        self._presence = pres
        try:
            for sig in STOP_SIGNALS:
                self._old_handlers[sig] = signal.signal(sig, self._on_signal)
            self._old_handlers[RESTART_SIGNAL] = signal.signal(RESTART_SIGNAL, self._on_restart)
        except ValueError:       # not the main thread (tests): no signal handling
            pass
        killed = presence.kill_orphan_agent(previous, AGENT_GRACE_S)
        if killed:
            self.log(f"agent orphelin du superviseur précédent arrêté (pid {killed})")
        self._recover()

    def close(self) -> None:
        if self._port_slot:
            self._port_slot.release()
            self._port_slot = None
        for sig, old in self._old_handlers.items():
            signal.signal(sig, old)
        self._old_handlers.clear()
        if self._presence:
            self._presence.release()
            self._presence = None

    def _on_signal(self, signum: int, frame: object) -> None:
        if self._releasing:
            return                        # already unwinding: let the hand-back finish
        first = self._stop_signal is None
        self._stop_signal = signal.Signals(signum).name
        if first and self._busy and not self._agent_running:
            self.log(f"{self._stop_signal} : arrêt après le traitement du résultat en cours "
                     "(renvoyer le signal pour l'interrompre ; il sera repris au redémarrage)")
            return
        raise Stopping(self._stop_signal)

    def _on_restart(self, signum: int, frame: object) -> None:
        held = self._current
        if self._releasing or not self._agent_running or not held or held[1] not in tasks.CLAIMED:
            self.log("relance demandée : aucun agent en cours sur une tâche, la consigne servira à la prochaine tentative")
            return
        raise TaskRestart(held[0])

    def _restart_held(self) -> bool:
        """TaskRestart: drop whatever the interrupted agent wrote as result, hand the task back."""
        self._releasing = True
        try:
            tid, status = self._current
            (self.lay.task_wt(tid) / results.RESULT_FILE).unlink(missing_ok=True)
            self.lay.result_stash(tid).unlink(missing_ok=True)
            self._hand_back(tid, status, "relancée par l'humain avec une consigne : tentative non comptée")
        finally:
            self._releasing = False
        return True

    def _notes(self) -> str:
        try:
            return self.lay.notes.read_text(encoding="utf-8")
        except OSError:
            return ""

    @contextlib.contextmanager
    def _finishing(self):
        """Processing a result (checks, commit, merge): a first stop signal waits for its end."""
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1
        if not self._busy and self._stop_signal:
            raise Stopping(self._stop_signal)

    def _checkpoint(self) -> None:
        if self._stop_signal:
            raise Stopping(self._stop_signal)

    def _recover(self) -> None:
        """Tasks this id still holds belong to a supervisor that died: resume from the agent's result when
        there is one, hand the task back (no attempt spent) otherwise."""
        s = self.bb.read()
        held = [copy.deepcopy(t) for t in s["tasks"] if t["status"] in tasks.CLAIMED and t["claimed_by"] == self.agent_id]
        audit = s.get("audit") or {}
        if audit.get("status") == tasks.RUNNING and audit.get("claimed_by") == self.agent_id:
            with self._merge_lock("reprise de l'audit", tasks.AUDIT_ID):
                gitops.discard_changes(self.lay.integration_wt)
                with self.bb.modify() as s2:
                    tasks.hand_back_audit(s2, self.agent_id, "superviseur redémarré : audit rendu sans perdre d'essai")
            self.log("audit de sécurité interrompu : rendu")
        for t in held:
            self._guarded(lambda t=t: self._resume(t))

    def _resume(self, task: dict) -> bool:
        tid, status = task["id"], task["status"]
        self._current, self._task = (tid, status), task
        wt = self.lay.task_wt(tid)
        stash = self._stash_result(tid, wt / results.RESULT_FILE)
        if not stash:
            self._hand_back(tid, status, "superviseur redémarré : tâche rendue sans perdre d'essai")
            return True
        self._agent_log = self._last_agent_log(task)
        self.log(f"{tid} : reprise du résultat de l'agent laissé par le superviseur précédent")
        if status == tasks.IN_PROGRESS:
            self._finish_work(task, wt, stash, timed_out=False)
        else:
            self._finish_review(task, wt, stash, timed_out=False)
        return True

    def _last_agent_log(self, task: dict) -> Path | None:
        logs = sorted(self.lay.logs.glob(f"{task['id']}.{self.role.name}.a{task['attempt']}.*.log"))
        return logs[-1] if logs else None

    def _stash_result(self, tid: str, result_path: Path) -> Path | None:
        """Move the agent's result out of the worktree (checks and formatters must not see it); None if there is none."""
        stash = self.lay.result_stash(tid)
        if result_path.exists():
            stash.parent.mkdir(parents=True, exist_ok=True)
            os.replace(result_path, stash)
        return stash if stash.exists() else None

    def _hand_back(self, tid: str, status: str, note: str) -> None:
        """Give a claimed task back as if it had not been claimed, keeping the agent's partial work."""
        wt = self.lay.task_wt(tid)
        if status == tasks.IN_PROGRESS:
            if wt.exists():
                gitops.commit_all(wt, f"{tid}: travail interrompu (arrêt du superviseur)")
            self._undo_claim(tid, tasks.IN_PROGRESS, tasks.TODO, note)
        elif status == tasks.REVIEWING:
            if wt.exists():
                gitops.discard_changes(wt)
            self._undo_claim(tid, tasks.REVIEWING, tasks.TO_REVIEW, note)
        self.log(f"{tid} : rendue ({note})")

    def _release_held(self) -> None:
        """Stopping: hand back the task held, unless the agent had finished (then resumed at restart)."""
        self._releasing = True
        held = self._current
        if not held or held[1] not in tasks.CLAIMED:
            return     # APPROVED: _merge undid its unfinished merge, the task stays APPROVED for any supervisor
        tid, status = held
        if self._stash_result(tid, self.lay.task_wt(tid) / results.RESULT_FILE):
            self.log(f"{tid} : arrêt pendant le traitement du résultat ; {self.agent_id} le reprendra au redémarrage")
            return
        self._hand_back(tid, status, f"superviseur arrêté ({self._stop_signal}) : tâche rendue sans perdre d'essai")

    def _slot_env(self) -> dict[str, str]:
        """This supervisor's slot and port range: concurrent checks of different worktrees never share a port."""
        if self._port_slot is None:
            self._port_slot = slots.Slot(self.lay.dir / "slots", "port")
        i = self._port_slot.index
        return {"FACTORY_SLOT": str(i), "FACTORY_PORT_BASE": str(self.cfg.port_base + self.cfg.port_span * i),
                "FACTORY_PORT_SPAN": str(self.cfg.port_span)}

    def _adapter_env(self) -> dict[str, str]:
        """Configuration the provider's adapter generates for this role (see adapters.py)."""
        if (self.cfg.adapters or {}).get(self.role.provider) == "opencode":
            d = adapters.opencode_config_dir(self.lay.dir, self.cfg.base_dir, self.role.name, self.role.skills)
            return {"OPENCODE_CONFIG_DIR": str(d)}
        return {}

    def _task_id(self) -> str | None:
        if self._task:
            return self._task.get("id")
        return self._current[0] if self._current else None

    def _show_activity(self) -> None:
        if not self._presence:
            return
        what, tid, since = self._doing[-1] if self._doing else (None, None, None)
        self._presence.update(activity=what, activity_task=tid, activity_since=since)

    @contextlib.contextmanager
    def _activity(self, what: str, task_id: str | None = None):
        """What the supervisor is doing outside the agent (FE-028), for `factory status`."""
        self._doing.append((what, task_id or self._task_id(), presence.now_iso()))
        self._show_activity()
        try:
            yield
        finally:
            self._doing.pop()
            self._show_activity()

    @contextlib.contextmanager
    def _merge_lock(self, what: str, task_id: str | None = None):
        """The merge lock, showing the wait for it, then `what` while it is held."""
        with contextlib.ExitStack() as stack:
            with self._activity("attente du verrou de merge", task_id):
                stack.enter_context(file_lock(self.lay.merge_lock))
            stack.enter_context(self._activity(what, task_id))
            yield

    def _shell(self, command: str, cwd: Path) -> tuple[bool, str]:
        """Project commands (checks, format, post_worktree) run agent-written code: no secrets for them."""
        return run_shell(command, cwd, env=config.scrub_env(dict(os.environ), self.cfg.secret_env) | self._slot_env())

    def _limited(self, name: str, limit: int):
        def on_wait() -> None:
            self.log(f"en attente d'un créneau {name} (max {limit} à la fois)")
            if self._presence:
                self._presence.update(activity=f"attente d'un créneau {name}")
        return slots.limited(self.lay.dir / "slots", name, limit, on_wait=on_wait)

    def _install(self, cwd: Path) -> tuple[bool, str]:
        where = "l'intégration" if cwd == self.lay.integration_wt else "le worktree"
        what = f"installation (post_worktree) dans {where}"
        with self._activity(what), self._limited("install", self.cfg.max_parallel_installs), self._activity(what):
            with self._finishing():      # an install cut short would be taken as done by the next attempt
                return self._shell(self.cfg.post_worktree, cwd)

    def _check(self, command: str, cwd: Path) -> tuple[bool, str]:
        where = "l'intégration" if cwd == self.lay.integration_wt else "le worktree"
        with self._activity(f"checks dans {where}"), self._limited("checks", self.cfg.max_parallel_checks), \
                self._activity(f"checks dans {where} : {command[:60]}"):
            return self._shell(command, cwd)

    def _deps_fingerprint(self, wt: Path) -> str | None:
        """Hash of post_worktree and the dependency files it installs from; None when there are none."""
        patterns = self.cfg.post_worktree_inputs or DEFAULT_DEP_FILES
        files = sorted(f for f in gitops.ls_files(wt) if any(tasks.path_matches(f, p) for p in patterns))
        if not files:
            return None
        h = hashlib.sha256(self.cfg.post_worktree.encode())
        for f in files:
            h.update(f.encode() + b"\0")
            try:
                h.update((wt / f).read_bytes())
            except OSError:
                h.update(b"<absent>")
        return h.hexdigest()

    def _prepare_integration(self) -> bool:
        """Run post_worktree in the integration worktree before checking it: it was never prepared like
        a task worktree, and a merge may change the dependencies (lockfiles). Skipped when they are the same
        as at its last successful run. False when it fails: an environment problem, not the task's fault."""
        if not self.cfg.post_worktree:
            return True
        integ, stamp = self.lay.integration_wt, self.lay.dir / "integration-deps.sha"
        fingerprint = self._deps_fingerprint(integ)
        if fingerprint and stamp.is_file() and stamp.read_text().strip() == fingerprint:
            return True
        stamp.unlink(missing_ok=True)
        ok, out = self._install(integ)
        if not ok:
            self._error("environment", f"post_worktree a échoué dans l'intégration :\n{out}")
            self.log("post_worktree en échec dans l'intégration : merges et checks finaux en pause 15 min")
            self._integration_env_pause = time.monotonic() + 15 * 60
        elif fingerprint:
            stamp.write_text(fingerprint + "\n")
        return ok

    def _config_stamp(self) -> tuple[int, int] | None:
        try:
            st = self.lay.config.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _reload_config(self) -> bool:
        """`factory reconfigure` changed the frozen config: take it between two tasks. False when this
        supervisor's role no longer exists (it must stop)."""
        stamp = self._config_stamp()
        if stamp == self._cfg_stamp:
            return True
        self._cfg_stamp = stamp
        try:
            cfg = config.load(self.lay.config)
        except config.ConfigError as e:
            self.log(f"nouvelle configuration illisible, l'ancienne est gardée : {e}")
            return True
        if self.role.name not in cfg.roles:
            self.log(f"le rôle {self.role.name} n'existe plus dans la configuration : arrêt")
            return False
        old = self.role
        self.cfg, self.role = cfg, cfg.roles[self.role.name]
        change = f" (provider {old.provider} → {self.role.provider})" if old.provider != self.role.provider else ""
        self.log(f"configuration rechargée{change}")
        return True

    def merge_base(self, ref: str, run_checks: bool = True, force: bool = False) -> str:
        """`factory sync-base`: merge a commit from outside the factory (the project's main branch) into the
        integration, under the merge lock, then check it like any merge. Raises GitError (merge undone) on a
        conflict or failing checks. Returns the merge commit, or "" if the integration already had it."""
        root, integ = self.lay.root, self.lay.integration_wt
        sha = gitops.git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()
        if gitops.is_ancestor(root, sha, self.cfg.integration_branch):
            return ""
        env = gitops.environment_paths(integ, gitops.added_files(integ, "HEAD", sha))
        if env and not force:
            raise gitops.GitError(
                f"{ref} commite des chemins d'environnement (installés ou ignorés par l'intégration) : "
                + ", ".join(env[:20]) + (" …" if len(env) > 20 else "")
                + f"\nils remplaceraient les installations de l'intégration. Retirez-les de la branche "
                  f"(`git rm -r --cached …`), ou `factory sync-base {ref} --force` s'ils doivent vraiment être suivis.")
        with self._merge_lock(f"synchronisation avec {ref}"):
            before = gitops.head(integ)
            ok, info = gitops.merge_branch(integ, sha, f"factory: synchronisation avec {ref}")
            if not ok:
                raise gitops.GitError(f"conflit en mergeant {ref} dans l'intégration (rien n'a changé) :\n{info[-2000:]}")
            try:
                cmd = self.cfg.integration_checks if run_checks else ""
                if cmd:
                    if not self._prepare_integration():
                        raise gitops.GitError("post_worktree a échoué dans l'intégration (voir `factory errors`)")
                    ok, out = self._check(cmd, integ)
                    gitops.remove_untracked(integ)
                    if not ok:
                        raise gitops.GitError(f"`{cmd}` échoue une fois {ref} mergé :\n{out}")
            except BaseException:
                gitops.reset_to(integ, before)    # the integration only holds what passed its checks
                raise
            with self.bb.modify() as s:
                s["events"].append({"at": tasks.now_iso(), "task": None, "from": None, "to": None, "by": "human",
                                    "note": f"intégration synchronisée avec {ref} ({sha[:12]}) : {info[:12]}"})
            return info

    def log(self, msg: str) -> None:
        try:
            self._log(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{self.agent_id}] {msg}")
        except OSError:      # terminal gone (tmux session killed): logging must not stop the hand-back
            pass

    # ---- loop -------------------------------------------------------------

    def run_forever(self, poll_s: float = 15) -> None:
        """Loop until the goal is complete, a stop signal, or `factory stop --after-task`."""
        try:
            self.start()
            self.log(f"démarré (rôle {self.role.name}, provider {self.role.provider}, pid {os.getpid()})")
            while True:
                if self._presence and self._presence.stop_requested():
                    self.log("arrêt demandé (`factory stop --after-task`)")
                    return
                if tasks.goal_complete(self.bb.read()):
                    self.log("objectif terminé, arrêt")
                    return
                if not self._reload_config():
                    return
                if self._presence:
                    self._presence.update()
                if not self.run_once():
                    time.sleep(poll_s)   # also while the provider is paused: the pause is in the state
        except Stopping as e:
            self.log(f"arrêté ({e})")
        finally:
            self.close()

    def run_once(self) -> bool:
        """Process at most one unit of work. Returns False when there was nothing to do.

        A crash of the supervisor itself is recorded in errors/, the task it held is handed
        back (counted as an attempt, so a crash loop still ends in BLOCKED) and the loop goes on.
        A stop signal hands the task back without counting it, then propagates `Stopping`.
        """
        return self._guarded(self._run_once)

    def _guarded(self, fn: Callable[[], bool]) -> bool:
        self._current, self._task, self._agent_log, self.crashed = None, None, None, False
        self.rate_limited = False
        try:
            self._checkpoint()
            return fn()
        except Stopping:
            self._release_held()
            raise
        except TaskRestart:
            return self._restart_held()
        except Exception as e:  # noqa: BLE001 — the supervisor must survive its own bugs
            held = self._current is not None
            self._handle_crash(e)
            return held  # False when nothing was held: the caller sleeps instead of crash-looping
        finally:
            self._doing.clear()
            if self._presence:
                self._presence.update(task=None, agent_pid=None, agent_start=None, activity=None, activity_task=None,
                                      activity_since=None)

    def _handle_crash(self, exc: Exception) -> None:
        self.crashed = True
        tb = traceback.format_exc()
        held = self._current
        self.log(f"ERREUR interne : {exc!r} — voir {self.lay.errors}")
        self._error("supervisor_crash", f"{type(exc).__name__}: {exc}", traceback=tb)
        if not held:
            return
        tid, status = held
        reason = f"erreur interne de la factory (pas votre travail) : {type(exc).__name__}: {exc}"
        try:
            if status == tasks.IN_PROGRESS:
                self._apply(tid, status, lambda s, t: tasks.reject(s, t, self.agent_id, reason, self.cfg.max_attempts))
            elif status == tasks.REVIEWING:
                self._apply(tid, status, lambda s, t: tasks.invalid_review(s, t, self.agent_id, reason, self.cfg.max_attempts))
            elif status == tasks.APPROVED:
                self._apply(tid, status, lambda s, t: tasks.move(s, t, tasks.BLOCKED, self.agent_id, reason[:200]))
        except Exception as e2:  # noqa: BLE001 — state itself unusable: the lease will hand the task back
            self.log(f"{tid} : impossible de rendre la tâche ({e2!r}), le bail la rendra")

    def _error(self, kind: str, message: str, traceback: str | None = None) -> None:
        t = self._task
        try:
            errors.record(self.lay.errors, kind, task_id=t["id"] if t else (self._current or (None,))[0],
                          attempt=t["attempt"] if t else None, agent_id=self.agent_id, message=message,
                          log=self._agent_log, traceback=traceback)
        except OSError as e:
            self.log(f"impossible d'enregistrer l'erreur {kind} : {e}")

    def _run_once(self) -> bool:
        with self.bb.modify() as s:
            for tid in tasks.release_expired(s, self.cfg.lease_minutes):
                self.log(f"{tid} : bail expiré, tâche rendue")
        self._reap_dead()
        if self._run_final_checks():
            return True
        if time.monotonic() < self._local_pause:      # environment failure just now: let the machine recover
            return self.role.kind == "reviewer" and self._finish_pending_merges()
        paused = tasks.provider_paused_until(self.bb.read(), self.role.provider)
        if paused:
            if paused != self._announced_pause:
                self._announced_pause = paused
                self.log(f"provider {self.role.provider} en pause jusqu'à {paused:%Y-%m-%d %H:%M} UTC : aucun agent lancé")
            if self._presence:
                self._presence.update(paused_until=f"{paused:%Y-%m-%d %H:%M} UTC")
            # merging approved work launches no agent
            return self.role.kind == "reviewer" and self._finish_pending_merges()
        if self._announced_pause and self._presence:
            self._presence.update(paused_until=None)
        self._announced_pause = None
        if self.cfg.audit.enabled and self.role.name == self.cfg.audit.role and self._run_audit():
            return True
        if self.role.kind == "reviewer":
            if self._finish_pending_merges():
                return True
            with self.bb.modify() as s:
                t = tasks.claim_review(s, self.role.works_on, self.agent_id, self.role.name, self.cfg.reviews)
                task = copy.deepcopy(t) if t else None
            if task:
                self._current, self._task = (task["id"], tasks.REVIEWING), task
                self.log(f"{task['id']} : revue")
                self._review(task)
            return task is not None
        with self.bb.modify() as s:
            t = tasks.claim_work(s, self.role.works_on, self.agent_id)
            task = copy.deepcopy(t) if t else None
        if task:
            self._current, self._task = (task["id"], tasks.IN_PROGRESS), task
            self.log(f"{task['id']} : tentative {task['attempt']}")
            self._work(task)
        return task is not None

    def _reap_dead(self) -> None:
        """Supervisors that died without stopping (OOM, kill -9): stop their agent and hand their tasks back
        at once, without counting the attempt, instead of waiting for the lease. A task whose agent wrote its
        result is left for the restart of that supervisor (`factory up` restarts it) or `factory resume`."""
        dead = {r["id"]: r for r in presence.records(self.lay.agents) if not r["alive"] and r["id"] != self.agent_id}
        for rec in dead.values():
            if rec.get("agent_pid"):
                presence.kill_orphan_agent(rec, AGENT_GRACE_S)
        if not dead:
            return
        for t in self.bb.read()["tasks"]:
            tid, holder, status = t["id"], t["claimed_by"], t["status"]
            if status not in tasks.CLAIMED or holder not in dead or presence.is_alive(self.lay.agents, holder):
                continue
            wt = self.lay.task_wt(tid)
            if (wt / results.RESULT_FILE).exists() or self.lay.result_stash(tid).exists():
                continue
            if wt.exists():
                if status == tasks.IN_PROGRESS:
                    gitops.commit_all(wt, f"{tid}: travail interrompu (superviseur {holder} mort)")
                else:
                    gitops.discard_changes(wt)
            with self.bb.modify() as s:
                t2 = tasks.get(s, tid)
                if (t2["status"], t2["claimed_by"]) != (status, holder) or presence.is_alive(self.lay.agents, holder):
                    continue
                if status == tasks.IN_PROGRESS:
                    t2["attempt"] -= 1
                tasks.move(s, t2, tasks.TODO if status == tasks.IN_PROGRESS else tasks.TO_REVIEW, self.agent_id,
                           f"superviseur {holder} mort : tâche rendue sans compter d'essai")
            self.log(f"{tid} : superviseur {holder} mort, tâche rendue sans compter d'essai")

    # ---- state helpers ----------------------------------------------------

    def _apply(self, tid: str, expected: str, fn: Callable[[dict, dict], None]) -> bool:
        """Apply `fn` only if the task is still in `expected` status and claimed by us."""
        with self.bb.modify() as s:
            t = tasks.get(s, tid)
            if t["status"] != expected or (expected in tasks.CLAIMED and t["claimed_by"] != self.agent_id):
                self.log(f"{tid} : n'est plus réclamée par moi ({t['status']}), résultat ignoré")
                return False
            fn(s, t)
            return True

    def _reject(self, tid: str, expected: str, reason: str) -> None:
        self.log(f"{tid} : renvoyée — {reason.splitlines()[0][:120]}")
        self._apply(tid, expected, lambda s, t: tasks.reject(s, t, self.agent_id, reason, self.cfg.max_attempts))

    def _block(self, tid: str, expected: str, reason: str, kind: str) -> None:
        self.log(f"{tid} : BLOCKED — {reason[:120]}")
        self._error(kind, reason)

        def fn(s: dict, t: dict) -> None:
            t["feedback"].append({"attempt": t["attempt"], "by": self.agent_id, "reason": reason})
            tasks.move(s, t, tasks.BLOCKED, self.agent_id, reason[:200])

        self._apply(tid, expected, fn)

    # ---- agent execution --------------------------------------------------

    def _run_agent(self, prompt: str, task: dict, wt: Path, result_path: Path,
                   timeout_minutes: int | None = None, extra_args: tuple[str, ...] = (),
                   label: str = "") -> tuple[int, bool]:
        cmd = self.cfg.agent_command(self.role, self.lay.root) + list(extra_args)
        env = config.scrub_env(dict(os.environ), self.cfg.secret_env, self.cfg.env_allow.get(self.role.provider, ())) | {
            # Some CLIs (opencode) take their working directory from $PWD, not from the process cwd:
            # an inherited PWD (the project root) would make the agent work outside its worktree.
            "PWD": str(wt),
            "FACTORY_ROLE": self.role.name,
            "FACTORY_AGENT_ID": self.agent_id,
            "FACTORY_TASK_ID": task["id"],
            "FACTORY_TASK_KIND": task["kind"],
            "FACTORY_ATTEMPT": str(task["attempt"]),
            "FACTORY_RESULT_FILE": str(result_path),
            "FACTORY_ARTIFACT": task.get("artifact") or "",
        } | self._slot_env() | self._adapter_env()
        self.lay.logs.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        log_path = self.lay.logs / f"{task['id']}.{self.role.name}.a{task['attempt']}.{stamp}{label}.log"
        self._agent_log = log_path
        self._checkpoint()     # a stop asked while preparing: launch nothing
        with open(log_path, "w", encoding="utf-8") as log:
            log.write(f"$ {' '.join(cmd)}\n=== PROMPT ===\n{prompt}\n=== OUTPUT ===\n")
            log.flush()
            try:
                proc = subprocess.Popen(cmd, cwd=wt, env=env, stdin=subprocess.PIPE, stdout=log,
                                        stderr=subprocess.STDOUT, text=True, start_new_session=True)
            except FileNotFoundError as e:
                raise ProviderUnavailable(f"CLI introuvable : {cmd[0]}") from e
            self._agent_running = True
            started = time.monotonic()
            if self._presence:   # lets a restarted supervisor kill this agent if we die without stopping it
                self._presence.update(task=task["id"], agent_pid=proc.pid, agent_start=presence.process_start(proc.pid),
                                      agent_since=presence.now_iso())
            try:
                proc.communicate(prompt, timeout=(timeout_minutes or self.role.timeout_minutes) * 60)
                return proc.returncode, False
            except subprocess.TimeoutExpired:
                kill_group(proc)
                return -9, True
            except BaseException as e:
                if isinstance(e, Stopping):
                    self._releasing = True    # a further signal must not cut the kill below short
                log.write(f"\n=== ARRÊT DU SUPERVISEUR ({self._stop_signal or 'erreur'}) : agent arrêté ===\n")
                kill_group(proc, grace_s=AGENT_GRACE_S)
                raise
            finally:
                self._agent_running = False
                self._agent_elapsed = time.monotonic() - started
                if self._presence:
                    self._presence.update(agent_pid=None, agent_start=None)

    def _undo_claim(self, tid: str, expected: str, back: str, note: str = "CLI de l'agent indisponible") -> None:
        """Hand the task back as if it had not been claimed: no attempt, no review failure is counted."""
        def fn(s: dict, t: dict) -> None:
            if back == tasks.TODO:
                t["attempt"] -= 1
            tasks.move(s, t, back, self.agent_id, note)

        self._apply(tid, expected, fn)

    def _hand_back_if_rate_limited(self, tid: str, expected: str, back: str) -> bool:
        """The agent produced no usable result because its provider refused: not the task's fault."""
        line = rate_limit_message(self._agent_log)
        if not line:
            return False
        self._pause_provider(tid, line)
        self._undo_claim(tid, expected, back, f"limite du fournisseur : {line[:150]}")
        return True

    def _pause_provider(self, what: str, line: str) -> None:
        """Pause this role's provider for every supervisor until its reset: one error per incident."""
        now = datetime.now(timezone.utc)
        with self.bb.modify() as s:
            until = tasks.pause_provider(s, self.role.provider, pause_end(line, now, self.cfg.rate_limit_pause_minutes))
        self.rate_limited = True
        self._announced_pause = until
        pause = f"provider {self.role.provider} en pause jusqu'à {until:%Y-%m-%d %H:%M} UTC"
        self.log(f"{what} : limite du fournisseur — {line} — {pause}")
        self._error("rate_limited", f"{line} — {pause}")

    def _start_failed(self, result_path: Path, timed_out: bool) -> str | None:
        if timed_out or result_path.exists() or rate_limit_message(self._agent_log):
            return None
        return start_failure(self._agent_log, self._agent_elapsed)

    def _pause_after_start_failure(self, why: str) -> None:
        """The CLI did not start: the machine or the provider is struggling. Back off, longer each time."""
        self._start_failures += 1
        minutes = min(2 ** self._start_failures, 30)
        self._local_pause = time.monotonic() + minutes * 60
        self._error("agent_start_failed", f"{why} — superviseur en pause {minutes} min")
        self.log(f"la CLI de l'agent n'a pas démarré ({why[:120]}) : tâche rendue, pause {minutes} min")

    def _after_agent(self, task: dict, wt: Path, result_path: Path, code: int, timed_out: bool,
                     expected: str, back: str) -> bool:
        """Between the agent and its result: True when the task was handed back (the CLI never started).
        An agent that exited normally without its result file is asked once, in its own session, to write it."""
        why = self._start_failed(result_path, timed_out)
        if why:
            self._pause_after_start_failure(why)
            self._undo_claim(task["id"], expected, back, f"la CLI de l'agent n'a pas démarré : {why[:150]}")
            return True
        resume = (self.cfg.resume_args or {}).get(self.role.provider)
        if code == 0 and not timed_out and resume and not result_path.exists() \
                and not rate_limit_message(self._agent_log):
            self.log(f"{task['id']} : agent sorti sans fichier résultat, relance dans sa session pour l'écrire")
            prompt = prompts.result_reminder(self.role, task, str(result_path))
            self._run_agent(prompt, task, wt, result_path, min(15, self.role.timeout_minutes), resume, ".relance")
        if result_path.exists():
            self._start_failures = 0
        return False

    def _post_worktree_failed(self, tid: str, out: str) -> None:
        """post_worktree failed in a new worktree. Its half-done install is removed (the branch stays), so
        the next attempt installs again. Killed or out of time (machine saturated): handed back without
        counting the attempt, at most max_attempts times; any other failure blocks the task."""
        self._drop_worktree(tid)
        reason = f"post_worktree a échoué (environnement) :\n{out}"
        if not RESOURCE_FAILURE.search(out):
            self._block(tid, tasks.IN_PROGRESS, reason, "environment")
            return
        self._error("environment", reason)
        self._local_pause = time.monotonic() + LOCAL_PAUSE_S
        n = []

        def fn(s: dict, t: dict) -> None:
            t["env_failures"] = t.get("env_failures", 0) + 1
            n.append(t["env_failures"])
            if t["env_failures"] >= self.cfg.max_attempts:
                t["feedback"].append({"attempt": t["attempt"], "by": self.agent_id, "reason": reason})
                tasks.move(s, t, tasks.BLOCKED, self.agent_id, f"post_worktree tué {t['env_failures']} fois")
            else:
                t["attempt"] -= 1
                tasks.move(s, t, tasks.TODO, self.agent_id, "post_worktree tué (machine saturée) : tâche rendue")

        self._apply(tid, tasks.IN_PROGRESS, fn)
        self.log(f"{tid} : post_worktree tué ou en timeout ({n[0] if n else '?'}/{self.cfg.max_attempts}) : "
                 f"worktree supprimé, tâche rendue, pause {LOCAL_PAUSE_S // 60} min")

    # ---- doer -------------------------------------------------------------

    def _work(self, task: dict) -> None:
        tid = task["id"]
        wt, branch = self.lay.task_wt(tid), self.lay.task_branch(tid)
        try:
            created = gitops.ensure_worktree(self.lay.root, wt, branch, base=self.cfg.integration_branch)
        except gitops.GitError as e:
            self._block(tid, tasks.IN_PROGRESS, f"création du worktree impossible : {e}", "environment")
            return
        if created and self.cfg.post_worktree:
            ok, out = self._install(wt)
            if not ok:
                self._post_worktree_failed(tid, out)
                return
        if not created and not gitops.sync_with(wt, self.cfg.integration_branch):
            self.log(f"{tid} : conflit en synchronisant avec l'intégration, poursuite sur l'ancienne base")

        result_path = wt / results.RESULT_FILE
        result_path.unlink(missing_ok=True)
        self.lay.result_stash(tid).unlink(missing_ok=True)   # left by an earlier holder of the task
        state = self.bb.read()
        prompt = prompts.doer_prompt(self.cfg, self.role, task, str(result_path), tasks.pipeline(state),
                                     tasks.effective_protected(state, self.cfg.protected), self._notes())
        try:
            code, timed_out = self._run_agent(prompt, task, wt, result_path)
        except ProviderUnavailable as e:
            self._error("provider_unavailable", str(e))
            self._undo_claim(tid, tasks.IN_PROGRESS, tasks.TODO)
            raise SystemExit(f"[{self.agent_id}] {e}") from e
        if self._after_agent(task, wt, result_path, code, timed_out, tasks.IN_PROGRESS, tasks.TODO):
            gitops.commit_all(wt, f"{tid}: travail interrompu (CLI non démarrée)")
            return
        self._finish_work(task, wt, self._stash_result(tid, result_path) or self.lay.result_stash(tid), timed_out)

    def _finish_work(self, task: dict, wt: Path, result_path: Path, timed_out: bool) -> None:
        """Everything after the agent: validate, commit, check, submit. A stop signal waits for its end; if it
        is forced, the result stays in its stash and the next start of this id resumes from it."""
        with self._finishing():
            try:
                self._process_work(task, wt, result_path, timed_out)
            except Stopping:
                raise
            except BaseException:
                result_path.unlink(missing_ok=True)
                raise
            result_path.unlink(missing_ok=True)

    def _process_work(self, task: dict, wt: Path, result_path: Path, timed_out: bool) -> None:
        tid = task["id"]
        error, parsed = None, None
        try:
            parsed = results.parse_doer(task["kind"], results.load(result_path))
        except results.ResultError as e:
            error = str(e)
        if error and not timed_out and self._hand_back_if_rate_limited(tid, tasks.IN_PROGRESS, tasks.TODO):
            gitops.commit_all(wt, f"{tid}: travail interrompu par la limite du fournisseur")
            return
        if self.cfg.format and task["kind"] == tasks.CODE:
            ok_fmt, out_fmt = self._shell(self.cfg.format, wt)   # deterministic rewrite; failures are left to the checks
            if not ok_fmt:
                self.log(f"{tid} : formatage en échec (les checks trancheront) — {out_fmt.splitlines()[-1:] or ''}")
        summary = parsed["summary"] if parsed else "travail sans résultat valide"
        gitops.commit_all(wt, f"{tid}: {summary.splitlines()[0][:72]} (tentative {task['attempt']})")

        if timed_out:
            self._error("timeout", f"timeout après {self.role.timeout_minutes} min")
            self._reject(tid, tasks.IN_PROGRESS, f"timeout après {self.role.timeout_minutes} min")
            return
        if error:
            self._error("invalid_result", error)
            self._reject(tid, tasks.IN_PROGRESS, f"résultat invalide : {error}")
            return
        if parsed["status"] == "done" and task["kind"] == tasks.PLAN:
            problem = self._plan_reviews_problem(parsed["tasks"])
            if problem:
                self._error("invalid_result", problem)
                self._reject(tid, tasks.IN_PROGRESS, problem)
                return
        if parsed["status"] == "blocked":
            self._block(tid, tasks.IN_PROGRESS, f"bloqué par l'agent : {parsed['blocked_reason']}", "agent_blocked")
            return
        if tasks.is_phase(task):
            problem = self._phase_problem(task, wt)
            if problem:
                self._error("invalid_result", problem)
                self._reject(tid, tasks.IN_PROGRESS, problem)
                return
        else:
            protected = tasks.effective_protected(self.bb.read(), self.cfg.protected)
            touched = tasks.protected_violations(gitops.changed_files(wt, self.cfg.integration_branch),
                                                 protected, task.get("allow_protected", []))
            env = gitops.environment_paths(wt, gitops.added_files(wt, self.cfg.integration_branch))
            if env:
                msg = ("tu as commité des chemins d'environnement (dépendances installées, fichiers ignorés par le "
                       "projet) : " + ", ".join(env[:20]) + ". Retire-les du suivi (`git rm -r --cached …`) sans "
                       "toucher à l'installation : ils remplaceraient celle de l'intégration.")
                self._error("environment_path", msg)
                self._reject(tid, tasks.IN_PROGRESS, msg)
                return
            if touched:
                msg = ("tu as modifié des fichiers protégés (configuration des checks), que ta tâche n'est pas "
                       "autorisée à changer : " + ", ".join(touched[:20]) + ". Rends-leur leur contenu d'origine "
                       "et fais passer les checks en corrigeant le code ; si la tâche exige vraiment de les changer, "
                       "réponds `blocked` en expliquant pourquoi.")
                self._error("protected_path", msg)
                self._reject(tid, tasks.IN_PROGRESS, msg)
                return
        suppressions = []
        if task["kind"] == tasks.CODE and self.cfg.suppressions != "off":
            added = gitops.added_lines(wt, self.cfg.integration_branch)
            sources = {}
            for path in {p for p, _, _ in added if p.endswith(".py")}:
                try:
                    sources[path] = (wt / path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    pass
            suppressions = tasks.find_suppressions(added, (self.cfg.docs_dir,), sources)
            if suppressions and self.cfg.suppressions == "reject":
                msg = ("suppressions interdites dans ce projet (elles font taire un capteur ou un test) ; corrige "
                       "la cause au lieu de les ajouter :\n" + tasks.format_suppressions(suppressions))
                self._error("suppression_added", msg)
                self._reject(tid, tasks.IN_PROGRESS, msg)
                return
        checks = tasks.effective_checks(task, self.cfg.checks)
        if checks:
            ok, out = self._check(checks, wt)
            gitops.remove_untracked(wt)
            if not ok:
                self._error("checks_failed", f"`{checks}` :\n{out}")
                self._reject(tid, tasks.IN_PROGRESS, f"checks échoués (`{checks}`) :\n{out}")
                return

        def submit(s: dict, t: dict) -> None:
            t["summary"] = parsed["summary"]
            t["suppressions"] = suppressions
            if task["kind"] == "plan":
                t["output"] = parsed["tasks"]
            tasks.move(s, t, tasks.TO_REVIEW, self.agent_id)

        if self._apply(tid, tasks.IN_PROGRESS, submit):
            self.log(f"{tid} : soumise en revue")

    def _plan_reviews_problem(self, items: list[dict]) -> str | None:
        """Reviews a plan adds to a task must be reviewer roles that review code."""
        allowed = sorted(r.name for r in self.cfg.roles.values() if r.kind == "reviewer" and tasks.CODE in r.works_on)
        bad = sorted({r for it in items for r in it.get("reviews", []) if r not in allowed})
        if bad:
            return (f"plan invalide : `reviews` cite des rôles inconnus ou qui ne relisent pas le code : "
                    f"{', '.join(bad)} (rôles possibles : {', '.join(allowed)})")
        return None

    def _phase_problem(self, task: dict, wt: Path) -> str | None:
        """Mechanical floor of a phase: its document exists, and nothing outside docs_dir changed."""
        doc = wt / task["artifact"]
        text = doc.read_text(encoding="utf-8", errors="replace") if doc.is_file() else ""
        if not text.strip():
            return f"document attendu absent ou vide : {task['artifact']}"
        phase = self.cfg.phases.get(task["kind"])
        missing = [tasks.marker(m) for m in (phase.required_markers if phase else ()) if tasks.marker(m) not in text]
        if missing:
            return (f"{task['artifact']} : sections obligatoires absentes ; place chaque marqueur juste avant sa "
                    f"section : {', '.join(missing)}")
        docs = Path(self.cfg.docs_dir)
        outside = [f for f in gitops.changed_files(wt, self.cfg.integration_branch)
                   if not Path(f).is_relative_to(docs)]
        if outside:
            return (f"une phase ne modifie que {self.cfg.docs_dir}/ ; à retirer de la branche : "
                    + ", ".join(outside[:20]))
        return None

    # ---- reviewer ---------------------------------------------------------

    def _review_inputs(self, task: dict, wt: Path) -> list[dict]:
        """Run the role's input commands (e.g. a review tool such as ocr) on the task's worktree.
        Deterministic: they always run, whatever the agent would decide. A failure never blocks the review."""
        return self._run_inputs(task, wt, self.role.inputs_for(task["kind"]), self.role.inputs_env_allow,
                                self.role.timeout_minutes, "entrée de revue")

    def _run_inputs(self, task: dict, wt: Path, commands, env_allow, timeout_minutes: int, label: str) -> list[dict]:
        results_ = []
        env = config.scrub_env(dict(os.environ), self.cfg.secret_env, env_allow) | self._slot_env()
        limit = max(4000, self.cfg.review_diff_limit // 2)
        for i, raw in enumerate(commands, 1):
            cmd = raw.replace("{base}", self.cfg.integration_branch)
            self.log(f"{task['id']} : {label} `{cmd}`")
            code, out, err = run_group(["bash", "-c", cmd], wt, env, timeout_minutes * 60)
            ok = code == 0
            if code is None:
                err = f"{err}\ntimeout après {timeout_minutes} min"
            self.lay.logs.mkdir(parents=True, exist_ok=True)
            (self.lay.logs / f"{task['id']}.{self.role.name}.a{task['attempt']}.input{i}.log").write_text(
                f"$ {cmd}\n=== STDOUT ===\n{out}\n=== STDERR ===\n{err}", encoding="utf-8")
            if not ok:
                tail = "\n".join((err or out).strip().splitlines()[-15:])
                self._error("review_input_failed", f"`{cmd}` :\n{tail}")
            text = out if ok else "\n".join((err or out).strip().splitlines()[-15:])
            if len(text) > limit:
                text = text[:limit] + "\n[... output truncated ...]"
            results_.append({"command": cmd, "ok": ok, "output": text.strip()})
        gitops.discard_changes(wt)     # a tool must not leave anything behind in the reviewed tree
        return results_

    def _review(self, task: dict) -> None:
        tid = task["id"]
        wt = self.lay.task_wt(tid)
        if not wt.exists():
            self._block(tid, tasks.REVIEWING, "worktree de la tâche introuvable", "environment")
            return
        result_path = wt / results.RESULT_FILE
        result_path.unlink(missing_ok=True)
        self.lay.result_stash(tid).unlink(missing_ok=True)
        stat, diff = gitops.diff_since(wt, self.cfg.integration_branch)
        tool_inputs = self._review_inputs(task, wt)
        prompt = prompts.review_prompt(self.cfg, self.role, task, str(result_path), stat, diff,
                                       tasks.pipeline(self.bb.read()), tool_inputs, self._notes())
        try:
            code, timed_out = self._run_agent(prompt, task, wt, result_path)
        except ProviderUnavailable as e:
            self._error("provider_unavailable", str(e))
            self._undo_claim(tid, tasks.REVIEWING, tasks.TO_REVIEW)
            raise SystemExit(f"[{self.agent_id}] {e}") from e
        if self._after_agent(task, wt, result_path, code, timed_out, tasks.REVIEWING, tasks.TO_REVIEW):
            gitops.discard_changes(wt)
            return
        self._finish_review(task, wt, self._stash_result(tid, result_path) or self.lay.result_stash(tid), timed_out)

    def _finish_review(self, task: dict, wt: Path, result_path: Path, timed_out: bool) -> None:
        """Everything after the reviewer agent (see _finish_work)."""
        with self._finishing():
            try:
                self._process_review(task, wt, result_path, timed_out)
            except Stopping:
                raise
            except BaseException:
                result_path.unlink(missing_ok=True)
                raise
            result_path.unlink(missing_ok=True)

    def _process_review(self, task: dict, wt: Path, result_path: Path, timed_out: bool) -> None:
        tid = task["id"]
        error, review = None, None
        try:
            review = results.parse_review(results.load(result_path))
        except results.ResultError as e:
            error = str(e)
        if error and not timed_out and self._hand_back_if_rate_limited(tid, tasks.REVIEWING, tasks.TO_REVIEW):
            gitops.discard_changes(wt)
            return
        if gitops.has_tracked_changes(wt):
            error = "le reviewer a modifié des fichiers suivis (modifications annulées)"
        gitops.discard_changes(wt)  # also drops artefacts of the reviewer's own test runs
        if timed_out:
            error = f"timeout après {self.role.timeout_minutes} min"
        if error:
            self.log(f"{tid} : revue invalide — {error}")
            self._error("timeout" if timed_out else "invalid_review", error)
            self._apply(tid, tasks.REVIEWING,
                        lambda s, t: tasks.invalid_review(s, t, self.agent_id, error, self.cfg.max_attempts))
            return
        if review["verdict"] == "reject":
            self._reject(tid, tasks.REVIEWING, results.format_findings(review))
            return

        last = []

        def approve(s: dict, t: dict) -> None:
            last.append(tasks.approve_review(s, t, self.role.name, review, self.cfg.reviews, self.agent_id))

        if self._apply(tid, tasks.REVIEWING, approve):
            if last and last[0]:
                self.log(f"{tid} : approuvée")
                self._merge(tid)
            else:
                self.log(f"{tid} : approuvée par {self.role.name}, revue suivante")

    # ---- merge (only the supervisor merges, only approved work) ------------

    def _integration_green(self, task: dict, before: str) -> bool:
        """Run the integration checks on the merge just made. On failure, undo the merge and send the
        task back to its doer: the integration branch only ever holds work that passed them."""
        cmd = tasks.integration_checks(task, self.cfg.integration_checks)
        if not cmd:
            return True
        integ = self.lay.integration_wt
        try:
            if not self._prepare_integration():
                gitops.reset_to(integ, before)   # task stays APPROVED: the merge is retried once the env is fixed
                self._current = None
                return False
            ok, out = self._check(cmd, integ)
            gitops.remove_untracked(integ)
        except BaseException:
            gitops.reset_to(integ, before)   # never leave an unverified merge behind
            raise
        if ok:
            return True
        gitops.reset_to(integ, before)
        reason = (f"une fois mergé dans l'intégration, ton travail fait échouer `{cmd}` (merge annulé). "
                  "L'intégration a pu évoluer depuis ton départ : elle sera fusionnée dans ta branche au "
                  f"prochain essai. Sortie :\n{out}")
        self._error("integration_failed", f"`{cmd}` :\n{out}")
        self.log(f"{task['id']} : checks d'intégration en échec, merge annulé")
        self._apply(task["id"], tasks.APPROVED,
                    lambda s, t: tasks.reject(s, t, self.agent_id, reason, self.cfg.max_attempts))
        self._current = None
        return False

    def _run_final_checks(self) -> bool:
        """Once every task is merged, run the final checks on the integration (any supervisor does it)."""
        if not tasks.final_due(self.bb.read()):
            return False
        with self._merge_lock("checks finaux"):
            if not tasks.final_due(self.bb.read()):
                return False
            with self._finishing():
                return self._final_checks_locked()

    def _final_checks_locked(self) -> bool:
        if time.monotonic() < self._integration_env_pause or not self._prepare_integration():
            return False
        cmd, integ = self.cfg.final_checks, self.lay.integration_wt
        self.log(f"checks finaux : `{cmd}`")
        ok, out = self._check(cmd, integ)
        gitops.remove_untracked(integ)
        if not ok:
            self._error("final_checks_failed", f"`{cmd}` :\n{out}")
        with self.bb.modify() as s:
            created = tasks.record_final(s, ok, out, cmd, self.cfg.max_attempts, self.agent_id)
        self.log("checks finaux passés" if ok else
                 f"checks finaux en échec : {'tâche ' + created + ' créée' if created else 'abandon, voir `factory status`'}")
        return True

    # ---- final security audit ---------------------------------------------

    def _run_audit(self) -> bool:
        """Full security audit of the integration branch, once everything is merged and green. The report is
        retained in .factory/audit/run-N/ and its findings wait for a human (`factory proceed audit`)."""
        a_cfg = self.cfg.audit
        with self.bb.modify() as s:
            claimed = tasks.claim_audit(s, self.agent_id, a_cfg.timeout_minutes + 15)
            audit = copy.deepcopy(claimed) if claimed else None
            spec = s["goal"]["spec"]
            docs = [t["artifact"] for t in s["tasks"] if tasks.is_phase(t)]
        if not audit:
            return False
        pseudo = {"id": tasks.AUDIT_ID, "kind": "security-audit", "attempt": audit["attempt"]}
        self._task = pseudo
        self.log(f"audit de sécurité : tentative {audit['attempt']} (profil {a_cfg.profile})")
        wt = self.lay.integration_wt
        try:
            with self._merge_lock("audit de sécurité", tasks.AUDIT_ID):   # nothing merges while it reads the tree
                try:
                    return self._audit_in(wt, pseudo, audit, spec, docs)
                except Stopping:
                    self._releasing = True
                    gitops.discard_changes(wt)       # still under the merge lock
                    with self.bb.modify() as s:
                        if (s.get("audit") or {}).get("status") == tasks.RUNNING:
                            tasks.hand_back_audit(s, self.agent_id,
                                                  f"superviseur arrêté ({self._stop_signal}) : audit rendu sans perdre d'essai")
                    raise
        except Stopping:
            raise
        except Exception as e:  # noqa: BLE001 — hand the audit back (attempt spent), then the usual crash path
            with self.bb.modify() as s:
                if (s.get("audit") or {}).get("status") == tasks.RUNNING:
                    tasks.hand_back_audit(s, self.agent_id, f"erreur interne de la factory : {e!r}", count=True,
                                          max_attempts=self.cfg.max_attempts)
            raise

    def _audit_in(self, wt: Path, pseudo: dict, audit: dict, spec: str, docs: list[str]) -> bool:
        a_cfg = self.cfg.audit
        scratch = wt / SCRATCH_DIRNAME / "security-audit"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        result_path = wt / results.RESULT_FILE
        result_path.unlink(missing_ok=True)
        tool_inputs = self._run_inputs(pseudo, wt, a_cfg.inputs, a_cfg.inputs_env_allow, a_cfg.timeout_minutes,
                                       "outil d'audit")
        prompt = prompts.audit_prompt(self.cfg, self.role, str(scratch), str(result_path), docs, spec, tool_inputs,
                                      audit["attempt"], audit.get("errors") or [])
        try:
            _, timed_out = self._run_agent(prompt, pseudo, wt, result_path, a_cfg.timeout_minutes)
        except ProviderUnavailable as e:
            self._error("provider_unavailable", str(e))
            with self.bb.modify() as s:
                tasks.hand_back_audit(s, self.agent_id, str(e))
            raise SystemExit(f"[{self.agent_id}] {e}") from e

        why = self._start_failed(result_path, timed_out)
        if why:
            self._pause_after_start_failure(why)
            with self.bb.modify() as s:
                tasks.hand_back_audit(s, self.agent_id, f"la CLI de l'agent n'a pas démarré : {why[:150]}")
            gitops.discard_changes(wt)
            shutil.rmtree(scratch, ignore_errors=True)
            return True
        error, parsed = None, None
        try:
            parsed = results.parse_audit(results.load(result_path))
        except results.ResultError as e:
            error = str(e)
        result_path.unlink(missing_ok=True)
        if error and not timed_out and rate_limit_message(self._agent_log):
            line = rate_limit_message(self._agent_log)
            self._pause_provider("audit", line)
            with self.bb.modify() as s:
                tasks.hand_back_audit(s, self.agent_id, f"limite du fournisseur : {line}")
            gitops.discard_changes(wt)
            shutil.rmtree(scratch, ignore_errors=True)
            return True
        if gitops.has_tracked_changes(wt):
            error = "l'auditeur a modifié des fichiers suivis (modifications annulées, audit invalide)"
        gitops.discard_changes(wt)
        if timed_out:
            error = f"timeout après {a_cfg.timeout_minutes} min"

        run_dir = self.lay.dir / "audit" / f"run-{len(list((self.lay.dir / 'audit').glob('run-*'))) + 1}"
        run_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(scratch, run_dir, symlinks=True)    # retained as is; links are copied, never followed
        shutil.rmtree(scratch, ignore_errors=True)
        gitops.remove_untracked(wt)

        findings: list[dict] = []
        if not error:
            error = self._validate_audit(run_dir)
        if not error:
            try:
                findings = results.audit_findings(run_dir / "findings.json")
            except results.ResultError as e:
                error = str(e)
        if error:
            self.log(f"audit invalide — {error.splitlines()[0][:120]}")
            self._error("timeout" if timed_out else "invalid_audit", f"{error}\n(rapport conservé : {run_dir})")
            with self.bb.modify() as s:
                tasks.hand_back_audit(s, self.agent_id, error, count=True, max_attempts=self.cfg.max_attempts)
            return True
        with self.bb.modify() as s:
            tasks.record_audit(s, self.agent_id, self.role.name, str(run_dir.relative_to(self.lay.root)),
                               parsed["summary"], parsed["complete"], findings)
        self.log(f"audit terminé : {len(findings)} résultat(s), rapport {run_dir.relative_to(self.lay.root)}/REPORT.md")
        return True

    def _drop_worktree(self, tid: str) -> None:
        """A merged task's worktree is no longer needed (its branch is kept). Never fatal: `clean` sweeps."""
        wt = self.lay.task_wt(tid)
        if not wt.exists():
            return
        try:
            gitops.remove_worktree(self.lay.root, wt)
        except gitops.GitError as e:
            self.log(f"{tid} : worktree non supprimé ({e}) ; `factory clean` s'en chargera")

    def _validate_audit(self, run_dir: Path) -> str | None:
        if not (run_dir / "findings.json").is_file():
            return "findings.json absent du dossier de sortie de l'audit"
        for raw in self.cfg.audit.validate:
            cmd = raw.replace("{out}", shlex.quote(str(run_dir))).replace("{config}", shlex.quote(str(self.cfg.base_dir)))
            ok, out = run_shell(cmd, run_dir, timeout_s=600, env=config.scrub_env(dict(os.environ), self.cfg.secret_env))
            if not ok:
                return f"validation du rapport en échec `{cmd}` :\n" + "\n".join(out.strip().splitlines()[-20:])
        return None

    def _finish_pending_merges(self) -> bool:
        if time.monotonic() < self._integration_env_pause:
            return False
        pending = [t["id"] for t in self.bb.read()["tasks"] if t["status"] == tasks.APPROVED]
        return any([self._merge(tid) for tid in pending])

    def _merge(self, tid: str) -> bool:
        with self._finishing(), self._merge_lock("merge dans l'intégration", tid):
            if tasks.get(self.bb.read(), tid)["status"] != tasks.APPROVED:
                return False
            task = tasks.get(self.bb.read(), tid)
            self._current, self._task = (tid, tasks.APPROVED), task
            integ = self.lay.integration_wt
            before = gitops.head(integ)
            recorded = []
            try:
                return self._merge_locked(tid, task, integ, before, recorded)
            except BaseException:
                if not recorded:       # interrupted (forced stop, crash): no unrecorded merge stays behind
                    gitops.reset_to(integ, before)
                raise

    def _merge_locked(self, tid: str, task: dict, integ: Path, before: str, recorded: list) -> bool:
        ok, info = gitops.merge_branch(integ, self.lay.task_branch(tid),
                                       f"factory: merge {tid} — {task['desc'].splitlines()[0][:60]}")
        if ok and not self._integration_green(task, before):
            return True

        def finish(s: dict, t: dict) -> None:
            recorded.append(True)
            if ok:
                t["merge_commit"] = info
                tasks.move(s, t, tasks.MERGED, self.agent_id, info[:12])
                if tasks.is_gate(t) and self.cfg.gate(t["kind"]) == "auto":
                    tasks.advance(s, t, self.agent_id)
            else:
                t["feedback"].append({"attempt": t["attempt"], "by": self.agent_id,
                                      "reason": f"conflit de merge avec l'intégration :\n{info[-2000:]}"})
                tasks.move(s, t, tasks.BLOCKED, self.agent_id, "conflit de merge")

        if not ok:
            self._error("merge_conflict", info[-4000:])
        merged = self._apply(tid, tasks.APPROVED, finish) and ok
        self._current = None
        if merged and not self.cfg.keep_merged_worktrees:
            self._drop_worktree(tid)
        self.log(f"{tid} : {'mergée ' + info[:12] if ok else 'BLOCKED (conflit de merge)'}")
        return True
