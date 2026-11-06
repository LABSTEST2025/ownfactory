"""Human-side operations: init, gates, unblock, status."""

from __future__ import annotations

import os
from pathlib import Path

from factory import config, errors, gitops, results, tasks
from factory.layout import DIRNAME, Layout
from factory.state import Blackboard

INITIAL_PLAN_ID = "P1"


class ProjectError(Exception):
    pass


def require_human() -> None:
    """Gate commands are for humans. Weak guard: agents inherit FACTORY_ROLE."""
    if os.environ.get("FACTORY_ROLE"):
        raise ProjectError("commande réservée à l'humain (lancée depuis une session d'agent)")


def init(root: Path, goal: str, config_path: Path | None = None) -> Layout:
    lay = Layout(root)
    if lay.dir.exists():
        raise ProjectError(f"{lay.dir} existe déjà : supprimez-le (et `git worktree prune`) pour repartir de zéro")
    if not gitops.has_head(root):
        raise ProjectError("le dépôt n'a aucun commit")
    goal_rel = Path(goal)
    if goal_rel.is_absolute():
        goal_rel = goal_rel.relative_to(root)
    if not (root / goal_rel).is_file():
        raise ProjectError(f"spec introuvable : {goal_rel}")
    if not gitops.is_committed(root, str(goal_rel)):
        raise ProjectError(f"{goal_rel} doit être suivi par git et commité (les worktrees partent des commits)")

    config.load(config_path or config.DEFAULT_CONFIG)  # validate before touching anything
    cfg = config.freeze(config_path or config.DEFAULT_CONFIG, lay.dir)
    gitops.add_excludes(root, [f"{DIRNAME}/", results.RESULT_FILE])
    if not gitops.branch_exists(root, cfg.integration_branch):
        gitops.git(root, "branch", cfg.integration_branch, "HEAD")
    gitops.ensure_worktree(root, lay.integration_wt, cfg.integration_branch, base=cfg.integration_branch)

    state = tasks.new_state(str(goal_rel))
    state["tasks"].append(tasks.new_task(
        INITIAL_PLAN_ID, "plan",
        desc="Decompose the goal spec into code tasks that can be implemented and reviewed independently.",
        done_when="The task list covers the whole spec; each task is cohesive, independently verifiable, "
                  "has an observable 'done when' and explicit dependencies.",
        spec=str(goal_rel),
    ))
    Blackboard(lay.state).create(state)
    return lay


def proceed(root: Path, plan_id: str) -> list[str]:
    require_human()
    bb = Blackboard(Layout(root).state)
    with bb.modify() as s:
        return tasks.expand_plan(s, tasks.get(s, plan_id), "human")


def unblock(root: Path, task_id: str, note: str) -> None:
    require_human()
    bb = Blackboard(Layout(root).state)
    with bb.modify() as s:
        t = tasks.get(s, task_id)
        if t["status"] != tasks.BLOCKED:
            raise ProjectError(f"{task_id} n'est pas BLOCKED ({t['status']})")
        t["feedback"].append({"attempt": t["attempt"], "by": "human", "reason": note})
        t["attempt"] = 0
        t["review_failures"] = 0
        tasks.move(s, t, tasks.TODO, "human", note[:200])


def status_text(root: Path) -> str:
    s = Blackboard(Layout(root).state).read()
    lines = [f"Objectif : {s['goal']['spec']}", ""]
    lines.append(f"{'ID':<14} {'TYPE':<5} {'STATUT':<12} {'ESSAI':<5} {'AGENT':<12} DESCRIPTION")
    for t in s["tasks"]:
        desc = t["desc"].splitlines()[0][:60]
        lines.append(f"{t['id']:<14} {t['kind']:<5} {t['status']:<12} {t['attempt']:<5} {t['claimed_by'] or '-':<12} {desc}")
    for t in tasks.pending_gates(s):
        lines.append(f"\n→ Plan {t['id']} approuvé et mergé : relisez-le puis lancez `factory proceed {t['id']}`")
        overrides = [it for it in t["output"] or [] if it.get("checks")]
        for it in overrides:
            lines.append(f"  ⚠ {it['id']} remplace les checks globaux par : {it['checks']}")
    for t in s["tasks"]:
        if t["status"] == tasks.BLOCKED:
            reason = t["feedback"][-1]["reason"] if t["feedback"] else "?"
            lines.append(f"\n✗ {t['id']} BLOCKED : {reason[:300]}\n  puis `factory unblock {t['id']} --note \"...\"`")
    n = len(errors.load_all(Layout(root).errors))
    if n:
        lines.append(f"\n⚠ {n} erreur(s) enregistrée(s) dans .factory/errors/ : `factory errors`")
    if tasks.goal_complete(s):
        lines.append("\n✓ Objectif terminé : tout est mergé dans la branche d'intégration.")
    return "\n".join(lines)
