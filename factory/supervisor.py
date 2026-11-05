"""Deterministic supervisor: one process per agent, wraps one role.

Loop: release expired leases -> claim a task -> run the agent CLI in the task's
worktree -> validate its result file -> commit / run checks / merge -> update state.
The agent never writes state or git history; the supervisor does, under rules
it enforces in code.
"""

from __future__ import annotations

import copy
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from factory import config, gitops, prompts, results, tasks
from factory.layout import Layout
from factory.state import Blackboard, file_lock


class ProviderUnavailable(Exception):
    pass


def run_shell(command: str, cwd: Path, timeout_s: int = 1800) -> tuple[bool, str]:
    try:
        p = subprocess.run(["bash", "-c", command], cwd=cwd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return False, f"timeout après {timeout_s}s : {command}"
    out = (p.stdout + p.stderr).strip().splitlines()
    return p.returncode == 0, "\n".join(out[-60:])


class Supervisor:
    def __init__(self, root: Path, role_name: str, agent_id: str, log: Callable[[str], None] = print):
        self.lay = Layout(Path(root))
        self.cfg = config.load(self.lay.config)
        if role_name not in self.cfg.roles:
            raise config.ConfigError(f"rôle inconnu : {role_name} (connus : {', '.join(self.cfg.roles)})")
        self.role = self.cfg.roles[role_name]
        self.agent_id = agent_id
        self.bb = Blackboard(self.lay.state)
        self._log = log

    def log(self, msg: str) -> None:
        self._log(f"[{self.agent_id}] {msg}")

    # ---- loop -------------------------------------------------------------

    def run_forever(self, poll_s: float = 15) -> None:
        self.log(f"démarré (rôle {self.role.name}, provider {self.role.provider})")
        while True:
            if tasks.goal_complete(self.bb.read()):
                self.log("objectif terminé, arrêt")
                return
            if not self.run_once():
                time.sleep(poll_s)

    def run_once(self) -> bool:
        """Process at most one unit of work. Returns False when there was nothing to do."""
        with self.bb.modify() as s:
            for tid in tasks.release_expired(s, self.cfg.lease_minutes):
                self.log(f"{tid} : bail expiré, tâche rendue")
        if self.role.kind == "reviewer":
            if self._finish_pending_merges():
                return True
            with self.bb.modify() as s:
                t = tasks.claim_review(s, self.role.works_on, self.agent_id)
                task = copy.deepcopy(t) if t else None
            if task:
                self.log(f"{task['id']} : revue")
                self._review(task)
            return task is not None
        with self.bb.modify() as s:
            t = tasks.claim_work(s, self.role.works_on, self.agent_id)
            task = copy.deepcopy(t) if t else None
        if task:
            self.log(f"{task['id']} : tentative {task['attempt']}")
            self._work(task)
        return task is not None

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

    def _block(self, tid: str, expected: str, reason: str) -> None:
        self.log(f"{tid} : BLOCKED — {reason[:120]}")

        def fn(s: dict, t: dict) -> None:
            t["feedback"].append({"attempt": t["attempt"], "by": self.agent_id, "reason": reason})
            tasks.move(s, t, tasks.BLOCKED, self.agent_id, reason[:200])

        self._apply(tid, expected, fn)

    # ---- agent execution --------------------------------------------------

    def _run_agent(self, prompt: str, task: dict, wt: Path, result_path: Path) -> tuple[int, bool]:
        cmd = self.cfg.providers[self.role.provider]
        env = os.environ | {
            "FACTORY_ROLE": self.role.name,
            "FACTORY_AGENT_ID": self.agent_id,
            "FACTORY_TASK_ID": task["id"],
            "FACTORY_TASK_KIND": task["kind"],
            "FACTORY_ATTEMPT": str(task["attempt"]),
            "FACTORY_RESULT_FILE": str(result_path),
        }
        self.lay.logs.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        log_path = self.lay.logs / f"{task['id']}.{self.role.name}.a{task['attempt']}.{stamp}.log"
        with open(log_path, "w", encoding="utf-8") as log:
            log.write(f"$ {' '.join(cmd)}\n=== PROMPT ===\n{prompt}\n=== OUTPUT ===\n")
            log.flush()
            try:
                proc = subprocess.Popen(cmd, cwd=wt, env=env, stdin=subprocess.PIPE, stdout=log,
                                        stderr=subprocess.STDOUT, text=True, start_new_session=True)
            except FileNotFoundError as e:
                raise ProviderUnavailable(f"CLI introuvable : {cmd[0]}") from e
            try:
                proc.communicate(prompt, timeout=self.role.timeout_minutes * 60)
                return proc.returncode, False
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                return -9, True

    def _undo_claim(self, tid: str, expected: str, back: str) -> None:
        def fn(s: dict, t: dict) -> None:
            if back == tasks.TODO:
                t["attempt"] -= 1
            tasks.move(s, t, back, self.agent_id, "CLI de l'agent indisponible")

        self._apply(tid, expected, fn)

    # ---- doer -------------------------------------------------------------

    def _work(self, task: dict) -> None:
        tid = task["id"]
        wt, branch = self.lay.task_wt(tid), self.lay.task_branch(tid)
        try:
            created = gitops.ensure_worktree(self.lay.root, wt, branch, base=self.cfg.integration_branch)
        except gitops.GitError as e:
            self._block(tid, tasks.IN_PROGRESS, f"création du worktree impossible : {e}")
            return
        if created and self.cfg.post_worktree:
            ok, out = run_shell(self.cfg.post_worktree, wt)
            if not ok:
                self._block(tid, tasks.IN_PROGRESS, f"post_worktree a échoué (environnement) :\n{out}")
                return
        if not created and not gitops.sync_with(wt, self.cfg.integration_branch):
            self.log(f"{tid} : conflit en synchronisant avec l'intégration, poursuite sur l'ancienne base")

        result_path = wt / results.RESULT_FILE
        result_path.unlink(missing_ok=True)
        prompt = prompts.doer_prompt(self.cfg, self.role, task, str(result_path))
        try:
            _, timed_out = self._run_agent(prompt, task, wt, result_path)
        except ProviderUnavailable as e:
            self._undo_claim(tid, tasks.IN_PROGRESS, tasks.TODO)
            raise SystemExit(f"[{self.agent_id}] {e}") from e

        error, parsed = None, None
        try:
            parsed = results.parse_doer(task["kind"], results.load(result_path))
        except results.ResultError as e:
            error = str(e)
        result_path.unlink(missing_ok=True)
        summary = parsed["summary"] if parsed else "travail sans résultat valide"
        gitops.commit_all(wt, f"{tid}: {summary.splitlines()[0][:72]} (tentative {task['attempt']})")

        if timed_out:
            self._reject(tid, tasks.IN_PROGRESS, f"timeout après {self.role.timeout_minutes} min")
            return
        if error:
            self._reject(tid, tasks.IN_PROGRESS, f"résultat invalide : {error}")
            return
        if parsed["status"] == "blocked":
            self._block(tid, tasks.IN_PROGRESS, f"bloqué par l'agent : {parsed['blocked_reason']}")
            return
        checks = tasks.effective_checks(task, self.cfg.checks)
        if checks:
            ok, out = run_shell(checks, wt)
            gitops.remove_untracked(wt)
            if not ok:
                self._reject(tid, tasks.IN_PROGRESS, f"checks échoués (`{checks}`) :\n{out}")
                return

        def submit(s: dict, t: dict) -> None:
            t["summary"] = parsed["summary"]
            if task["kind"] == "plan":
                t["output"] = parsed["tasks"]
            tasks.move(s, t, tasks.TO_REVIEW, self.agent_id)

        if self._apply(tid, tasks.IN_PROGRESS, submit):
            self.log(f"{tid} : soumise en revue")

    # ---- reviewer ---------------------------------------------------------

    def _review(self, task: dict) -> None:
        tid = task["id"]
        wt = self.lay.task_wt(tid)
        if not wt.exists():
            self._block(tid, tasks.REVIEWING, "worktree de la tâche introuvable")
            return
        result_path = wt / results.RESULT_FILE
        result_path.unlink(missing_ok=True)
        stat, diff = gitops.diff_since(wt, self.cfg.integration_branch)
        prompt = prompts.review_prompt(self.cfg, self.role, task, str(result_path), stat, diff)
        try:
            _, timed_out = self._run_agent(prompt, task, wt, result_path)
        except ProviderUnavailable as e:
            self._undo_claim(tid, tasks.REVIEWING, tasks.TO_REVIEW)
            raise SystemExit(f"[{self.agent_id}] {e}") from e

        error, review = None, None
        try:
            review = results.parse_review(results.load(result_path))
        except results.ResultError as e:
            error = str(e)
        result_path.unlink(missing_ok=True)
        if gitops.has_tracked_changes(wt):
            error = "le reviewer a modifié des fichiers suivis (modifications annulées)"
        gitops.discard_changes(wt)  # also drops artefacts of the reviewer's own test runs
        if timed_out:
            error = f"timeout après {self.role.timeout_minutes} min"
        if error:
            self.log(f"{tid} : revue invalide — {error}")
            self._apply(tid, tasks.REVIEWING,
                        lambda s, t: tasks.invalid_review(s, t, self.agent_id, error, self.cfg.max_attempts))
            return
        if review["verdict"] == "reject":
            self._reject(tid, tasks.REVIEWING, results.format_findings(review))
            return

        def approve(s: dict, t: dict) -> None:
            t["review"] = review
            tasks.move(s, t, tasks.APPROVED, self.agent_id, review["summary"][:200])

        if self._apply(tid, tasks.REVIEWING, approve):
            self.log(f"{tid} : approuvée")
            self._merge(tid)

    # ---- merge (only the supervisor merges, only approved work) ------------

    def _finish_pending_merges(self) -> bool:
        pending = [t["id"] for t in self.bb.read()["tasks"] if t["status"] == tasks.APPROVED]
        return any([self._merge(tid) for tid in pending])

    def _merge(self, tid: str) -> bool:
        with file_lock(self.lay.merge_lock):
            if tasks.get(self.bb.read(), tid)["status"] != tasks.APPROVED:
                return False
            task = tasks.get(self.bb.read(), tid)
            ok, info = gitops.merge_branch(self.lay.integration_wt, self.lay.task_branch(tid),
                                           f"factory: merge {tid} — {task['desc'].splitlines()[0][:60]}")

            def finish(s: dict, t: dict) -> None:
                if ok:
                    t["merge_commit"] = info
                    tasks.move(s, t, tasks.MERGED, self.agent_id, info[:12])
                    if t["kind"] == "plan" and self.cfg.plan_to_code == "auto":
                        tasks.expand_plan(s, t, self.agent_id)
                else:
                    t["feedback"].append({"attempt": t["attempt"], "by": self.agent_id,
                                          "reason": f"conflit de merge avec l'intégration :\n{info[-2000:]}"})
                    tasks.move(s, t, tasks.BLOCKED, self.agent_id, "conflit de merge")

            self._apply(tid, tasks.APPROVED, finish)
            self.log(f"{tid} : {'mergée ' + info[:12] if ok else 'BLOCKED (conflit de merge)'}")
            return True
