"""Task model and state machine. Pure functions over the state dict, no I/O.

Every status change goes through `move`, which refuses transitions that are not
in ALLOWED and records an event. This is the mechanical boundary: no prompt can
make a task jump from TODO to MERGED.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

TODO = "TODO"
IN_PROGRESS = "IN_PROGRESS"
TO_REVIEW = "TO_REVIEW"
REVIEWING = "REVIEWING"
APPROVED = "APPROVED"
MERGED = "MERGED"
BLOCKED = "BLOCKED"

ALLOWED = {
    (TODO, IN_PROGRESS),        # a doer claims
    (IN_PROGRESS, TO_REVIEW),   # submitted, checks passed
    (IN_PROGRESS, TODO),        # invalid result / checks failed / lease expired
    (IN_PROGRESS, BLOCKED),     # agent blocked, attempts exhausted, environment failure
    (TO_REVIEW, REVIEWING),     # a reviewer claims
    (REVIEWING, APPROVED),      # verdict approve
    (REVIEWING, TODO),          # verdict reject
    (REVIEWING, TO_REVIEW),     # invalid verdict / lease expired
    (REVIEWING, BLOCKED),       # attempts exhausted
    (APPROVED, MERGED),         # supervisor merged into integration
    (APPROVED, BLOCKED),        # merge conflict
    (BLOCKED, TODO),            # human unblock
}
CLAIMED = (IN_PROGRESS, REVIEWING)
ITEM_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class TransitionError(Exception):
    pass


class PlanError(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_state(spec: str) -> dict:
    return {
        "version": 1,
        "goal": {"spec": spec, "created_at": now_iso()},
        "tasks": [],
        "events": [],
    }


def new_task(task_id: str, kind: str, desc: str, done_when: str, spec: str,
             depends: list[str] | tuple[str, ...] = (), parent: str | None = None,
             checks: str | None = None) -> dict:
    return {
        "id": task_id,
        "kind": kind,
        "desc": desc,
        "done_when": done_when,
        "spec": spec,
        "depends": list(depends),
        "parent": parent,
        "checks": checks,           # None: the global [factory] checks apply
        "status": TODO,
        "attempt": 0,
        "review_failures": 0,
        "claimed_by": None,
        "claimed_at": None,
        "summary": None,
        "output": None,
        "feedback": [],
        "merge_commit": None,
        "expanded": False,
    }


def get(state: dict, task_id: str) -> dict:
    for t in state["tasks"]:
        if t["id"] == task_id:
            return t
    raise KeyError(f"tâche inconnue : {task_id}")


def move(state: dict, task: dict, to: str, actor: str, note: str = "") -> None:
    frm = task["status"]
    if (frm, to) not in ALLOWED:
        raise TransitionError(f"{task['id']} : transition {frm} -> {to} interdite")
    task["status"] = to
    if to not in CLAIMED:
        task["claimed_by"] = None
        task["claimed_at"] = None
    state["events"].append({"at": now_iso(), "task": task["id"], "from": frm, "to": to, "by": actor, "note": note})


def _claim(task: dict, agent_id: str) -> None:
    task["claimed_by"] = agent_id
    task["claimed_at"] = now_iso()


def deps_merged(state: dict, task: dict) -> bool:
    return all(get(state, d)["status"] == MERGED for d in task["depends"])


def claim_work(state: dict, kinds: tuple[str, ...], agent_id: str) -> dict | None:
    """Doer side: first TODO task of a handled kind whose dependencies are merged."""
    for t in state["tasks"]:
        if t["kind"] in kinds and t["status"] == TODO and deps_merged(state, t):
            move(state, t, IN_PROGRESS, agent_id, f"tentative {t['attempt'] + 1}")
            t["attempt"] += 1
            _claim(t, agent_id)
            return t
    return None


def claim_review(state: dict, kinds: tuple[str, ...], agent_id: str) -> dict | None:
    for t in state["tasks"]:
        if t["kind"] in kinds and t["status"] == TO_REVIEW:
            move(state, t, REVIEWING, agent_id)
            _claim(t, agent_id)
            return t
    return None


def reject(state: dict, task: dict, actor: str, reason: str, max_attempts: int) -> None:
    """Send work back to its doer with feedback; block once attempts are exhausted."""
    task["feedback"].append({"attempt": task["attempt"], "by": actor, "reason": reason})
    if task["attempt"] >= max_attempts:
        move(state, task, BLOCKED, actor, f"{max_attempts} tentatives épuisées")
    else:
        move(state, task, TODO, actor, reason[:200])


def invalid_review(state: dict, task: dict, actor: str, reason: str, max_attempts: int) -> None:
    """A review produced no usable verdict: put the task back in the review queue."""
    task["review_failures"] += 1
    if task["review_failures"] >= max_attempts:
        task["feedback"].append({"attempt": task["attempt"], "by": actor,
                                 "reason": f"revue invalide {task['review_failures']} fois (problème du reviewer, pas du travail) : {reason}"})
        move(state, task, BLOCKED, actor, f"revue invalide {task['review_failures']} fois : {reason[:200]}")
    else:
        move(state, task, TO_REVIEW, actor, f"revue invalide : {reason[:200]}")


def release_expired(state: dict, lease_minutes: int, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    released = []
    for t in state["tasks"]:
        if t["status"] in CLAIMED and t["claimed_at"]:
            if now - datetime.fromisoformat(t["claimed_at"]) > timedelta(minutes=lease_minutes):
                back = TODO if t["status"] == IN_PROGRESS else TO_REVIEW
                move(state, t, back, "supervisor", f"bail expiré ({t['claimed_by']})")
                released.append(t["id"])
    return released


def validate_plan_items(items: object) -> list[dict]:
    """Check a planner's task list: shape, unique ids, known dependencies, no cycle."""
    if not isinstance(items, list) or not items:
        raise PlanError("'tasks' doit être une liste non vide")
    out: list[dict] = []
    ids: set[str] = set()
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise PlanError(f"tasks[{i}] doit être un objet")
        tid = it.get("id")
        if not isinstance(tid, str) or not ITEM_ID.match(tid):
            raise PlanError(f"tasks[{i}].id doit correspondre à {ITEM_ID.pattern}")
        if tid in ids:
            raise PlanError(f"id dupliqué : {tid}")
        ids.add(tid)
        desc, done = it.get("desc"), it.get("done_when")
        if not isinstance(desc, str) or not desc.strip():
            raise PlanError(f"tasks[{i}].desc manquant")
        if not isinstance(done, str) or not done.strip():
            raise PlanError(f"tasks[{i}].done_when manquant")
        deps = it.get("depends", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise PlanError(f"tasks[{i}].depends doit être une liste d'ids")
        checks = it.get("checks")
        if checks is not None and (not isinstance(checks, str) or not checks.strip()):
            raise PlanError(f"tasks[{i}].checks doit être une commande non vide (omettre le champ = checks globaux)")
        out.append({"id": tid, "desc": desc.strip(), "done_when": done.strip(), "depends": list(dict.fromkeys(deps)),
                    "checks": checks.strip() if checks else None})
    graph = {it["id"]: it["depends"] for it in out}
    for tid, deps in graph.items():
        for d in deps:
            if d not in graph:
                raise PlanError(f"{tid} dépend de {d}, absent du plan")
            if d == tid:
                raise PlanError(f"{tid} dépend de lui-même")
    visiting, done_ids = set(), set()

    def visit(n: str) -> None:
        if n in done_ids:
            return
        if n in visiting:
            raise PlanError(f"cycle de dépendances autour de {n}")
        visiting.add(n)
        for d in graph[n]:
            visit(d)
        visiting.discard(n)
        done_ids.add(n)

    for n in graph:
        visit(n)
    return out


def expand_plan(state: dict, plan: dict, actor: str) -> list[str]:
    """Plan -> code transition: one code task per plan item, dependencies remapped."""
    if plan["kind"] != "plan" or plan["status"] != MERGED:
        raise TransitionError(f"{plan['id']} : seul un plan MERGED peut être lancé")
    if plan["expanded"]:
        raise TransitionError(f"{plan['id']} : déjà lancé")
    existing = {t["id"] for t in state["tasks"]}
    created = []
    for it in plan["output"] or []:
        cid = f"{plan['id']}-{it['id']}"
        if cid in existing:
            raise TransitionError(f"tâche {cid} déjà existante")
        deps = [f"{plan['id']}-{d}" for d in it["depends"]]
        state["tasks"].append(new_task(cid, "code", it["desc"], it["done_when"], plan["spec"], deps,
                                       parent=plan["id"], checks=it.get("checks")))
        created.append(cid)
    plan["expanded"] = True
    state["events"].append({"at": now_iso(), "task": plan["id"], "from": MERGED, "to": MERGED, "by": actor,
                            "note": f"plan lancé : {', '.join(created)}"})
    return created


def effective_checks(task: dict, default: str) -> str:
    """Mechanical checks for a code task: its own command if the approved plan set one, else the global one."""
    if task["kind"] != "code":
        return ""
    return task.get("checks") or default


def pending_gates(state: dict) -> list[dict]:
    return [t for t in state["tasks"] if t["kind"] == "plan" and t["status"] == MERGED and not t["expanded"]]


def goal_complete(state: dict) -> bool:
    return bool(state["tasks"]) and all(t["status"] == MERGED for t in state["tasks"]) and not pending_gates(state)
