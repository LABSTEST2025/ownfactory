"""Task model and state machine. Pure functions over the state dict, no I/O.

Every status change goes through `move`, which refuses transitions that are not
in ALLOWED and records an event. This is the mechanical boundary: no prompt can
make a task jump from TODO to MERGED.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tokenize
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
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
    (APPROVED, TODO),           # merged work broke the integration checks: merge undone, back to the doer
    (BLOCKED, TODO),            # human unblock / release
    (BLOCKED, TO_REVIEW),       # human release: the submitted work is reviewed again (only through `release`)
    (BLOCKED, APPROVED),        # human release: approved work blocked at merge, merge retried (only through `release`)
    (MERGED, TODO),             # human asks for a revision at a gate (only through `revise`)
}
CLAIMED = (IN_PROGRESS, REVIEWING)
PENDING, PASSED, FAILED = "pending", "passed", "failed"   # final checks status
RUNNING, DONE, ACCEPTED = "running", "done", "accepted"   # final security audit (with PENDING, FAILED)
AUDIT_ID = "audit"
PLAN, CODE = "plan", "code"
INITIAL_PLAN_ID = "P1"
ITEM_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class TransitionError(Exception):
    pass


class PlanError(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_audit(required: bool) -> dict:
    return {"required": required, "status": PENDING, "attempt": 0, "claimed_by": None, "claimed_at": None,
            "lease_minutes": None, "run_dir": None, "summary": None, "complete": None, "findings": [],
            "after_tasks": None}


def new_state(spec: str, phases: list[dict] | tuple[dict, ...] = (), final_checks: bool = False,
              audit: bool = False) -> dict:
    """`phases`: the run's upstream phases in order, each {name, artifact, desc, done_when}.
    `final_checks`: the goal is only complete once the final checks passed on the integration."""
    return {
        "version": 1,
        "goal": {"spec": spec, "created_at": now_iso()},
        "phases": [dict(ph) for ph in phases],
        "final": {"required": final_checks, "status": PENDING, "fixes": 0, "output": None},
        "audit": new_audit(audit),
        "tasks": [],
        "events": [],
    }


def new_task(task_id: str, kind: str, desc: str, done_when: str, spec: str,
             depends: list[str] | tuple[str, ...] = (), parent: str | None = None,
             checks: str | None = None, artifact: str | None = None,
             inputs: list[str] | tuple[str, ...] = (), allow_protected: list[str] | tuple[str, ...] = (),
             extra_reviews: list[str] | tuple[str, ...] = (), title: str | None = None) -> dict:
    return {
        "id": task_id,
        "kind": kind,
        "title": title,             # short label for `factory status` (plan items may give one)
        "desc": desc,
        "done_when": done_when,
        "spec": spec,
        "depends": list(depends),
        "parent": parent,
        "checks": checks,           # None: the global [factory] checks apply
        "artifact": artifact,       # phase tasks: the document they must write
        "inputs": list(inputs),     # approved upstream documents, binding for this task
        "allow_protected": list(allow_protected),   # protected paths the approved plan lets it change
        "extra_reviews": list(extra_reviews),       # reviewer roles added by the plan (e.g. security-auditor)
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


def plan_task(spec: str, inputs: list[str] | tuple[str, ...] = ()) -> dict:
    return new_task(
        INITIAL_PLAN_ID, PLAN,
        desc="Decompose the goal spec into code tasks that can be implemented and reviewed independently.",
        done_when="The task list covers the whole spec; each task is cohesive, independently verifiable, "
                  "has an observable 'done when' and explicit dependencies.",
        spec=spec, inputs=inputs,
    )


def phase_task(phase: dict, spec: str, inputs: list[str] | tuple[str, ...] = ()) -> dict:
    return new_task(phase["name"], phase["name"], phase["desc"], phase["done_when"], spec,
                    artifact=phase["artifact"], inputs=inputs)


def first_task(state: dict) -> dict:
    """The run starts with the first upstream phase, or directly with the plan."""
    spec = state["goal"]["spec"]
    return phase_task(state["phases"][0], spec) if state.get("phases") else plan_task(spec)


def pipeline(state: dict) -> list[str]:
    """Steps of this run, in order: its upstream phases, then the plan and the code."""
    return [ph["name"] for ph in state.get("phases", [])] + [PLAN, CODE]


def marker(name: str) -> str:
    return f"<!-- factory:{name} -->"


def is_phase(task: dict) -> bool:
    return bool(task.get("artifact"))


def is_gate(task: dict) -> bool:
    """Tasks whose merge opens a transition (to the next phase, the plan or the code)."""
    return task["kind"] != CODE


def get(state: dict, task_id: str) -> dict:
    for t in state["tasks"]:
        if t["id"] == task_id:
            return t
    raise KeyError(f"tâche inconnue : {task_id}")


def move(state: dict, task: dict, to: str, actor: str, note: str = "") -> None:
    frm = task["status"]
    if (frm, to) not in ALLOWED:
        raise TransitionError(f"{task['id']} : transition {frm} -> {to} interdite")
    if to == MERGED:
        _migrate_findings(state)        # before the merge changes what the former numbering showed
    task["status"] = to
    if to not in CLAIMED:
        task["claimed_by"] = None
        task["claimed_at"] = None
    state["events"].append({"at": now_iso(), "task": task["id"], "from": frm, "to": to, "by": actor, "note": note})
    if to == MERGED:
        number_findings(state)


def _claim(task: dict, agent_id: str) -> None:
    task["claimed_by"] = agent_id
    task["claimed_at"] = now_iso()


def title(task: dict) -> str:
    """Short label: the plan's title, else the first line of the description."""
    return task.get("title") or task["desc"].strip().splitlines()[0]


def titles(state: dict) -> dict[str, str]:
    """Short label of every task. Without a title from the plan, the first line of the description, minus the
    preamble its sibling tasks share (e.g. "Plan: docs/plan-P1.md (conventions)."), cut at a sentence end."""
    out = {t["id"]: title(t) for t in state["tasks"]}
    by_parent: dict[str, list[dict]] = {}
    for t in state["tasks"]:
        if not t.get("title") and t.get("parent"):
            by_parent.setdefault(t["parent"], []).append(t)
    for siblings in by_parent.values():
        if len(siblings) < 2:
            continue
        common = os.path.commonprefix([out[t["id"]] for t in siblings])
        cut = max(common.rfind(". "), common.rfind(": "))
        if cut < 10:
            continue
        for t in siblings:
            rest = out[t["id"]][cut + 2:].strip()
            if rest:
                out[t["id"]] = rest
    return out


def waiting_on(state: dict, task: dict) -> list[str]:
    """Dependencies not merged yet."""
    return [d for d in task["depends"] if get(state, d)["status"] != MERGED]


def remaining_levels(state: dict) -> dict[str, int]:
    """Unmerged tasks -> depth among unmerged tasks (0: nothing left to wait for)."""
    by_id = {t["id"]: t for t in state["tasks"]}
    levels: dict[str, int] = {}

    def level(tid: str) -> int:
        if tid not in levels:
            deps = [d for d in by_id[tid]["depends"] if by_id[d]["status"] != MERGED]
            levels[tid] = 1 + max(level(d) for d in deps) if deps else 0
        return levels[tid]

    for t in state["tasks"]:
        if t["status"] != MERGED:
            level(t["id"])
    return levels


def critical_path(state: dict) -> list[str]:
    """Longest chain of unmerged tasks, first to do first: the order that bounds the end of the run."""
    levels = remaining_levels(state)
    if not levels:
        return []
    by_id = {t["id"]: t for t in state["tasks"]}
    tid = max(levels, key=lambda k: (levels[k], -list(by_id).index(k)))
    path = [tid]
    while levels[tid]:
        tid = max((d for d in by_id[tid]["depends"] if d in levels), key=lambda d: levels[d])
        path.append(tid)
    return path[::-1]


def deps_merged(state: dict, task: dict) -> bool:
    return all(get(state, d)["status"] == MERGED for d in task["depends"])


def claim_work(state: dict, kinds: tuple[str, ...], agent_id: str) -> dict | None:
    """Doer side: first TODO task of a handled kind whose dependencies are merged."""
    for t in state["tasks"]:
        if t["kind"] in kinds and t["status"] == TODO and deps_merged(state, t):
            move(state, t, IN_PROGRESS, agent_id, f"tentative {t['attempt'] + 1}")
            t["attempt"] += 1
            t["reviews_done"] = []      # new work: every review starts over
            _claim(t, agent_id)
            return t
    return None


def review_chain(task: dict, chains: dict[str, tuple[str, ...]]) -> list[str]:
    """Reviewers of a task, in order: those of its kind, then those the approved plan added."""
    return list(dict.fromkeys([*chains.get(task["kind"], ()), *(task.get("extra_reviews") or [])]))


def next_reviewer(task: dict, chains: dict[str, tuple[str, ...]]) -> str | None:
    """The reviewer role whose turn it is on this task (None once every review approved)."""
    done = task.get("reviews_done") or []
    pending = [r for r in review_chain(task, chains) if r not in done]
    return pending[0] if pending else None


def claim_review(state: dict, kinds: tuple[str, ...], agent_id: str, role: str | None = None,
                 chains: dict[str, tuple[str, ...]] | None = None) -> dict | None:
    """Reviewer side: first TO_REVIEW task of a handled kind whose next review is this role's."""
    for t in state["tasks"]:
        if t["kind"] in kinds and t["status"] == TO_REVIEW and (chains is None or next_reviewer(t, chains) == role):
            move(state, t, REVIEWING, agent_id)
            _claim(t, agent_id)
            return t
    return None


def approve_review(state: dict, task: dict, role: str, review: dict, chains: dict[str, tuple[str, ...]],
                   actor: str) -> bool:
    """Record one reviewer's approval. True when it was the last review: the task is APPROVED."""
    task.setdefault("reviews", []).append({"role": role, "attempt": task["attempt"], **review})
    task["reviews_done"] = [*(task.get("reviews_done") or []), role]
    task["review"] = review
    nxt = next_reviewer(task, chains)
    if nxt:
        move(state, task, TO_REVIEW, actor, f"approuvée par {role}, revue suivante : {nxt}")
        return False
    move(state, task, APPROVED, actor, review["summary"][:200])
    return True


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


def release(state: dict, task: dict, to: str | None, actor: str, chains: dict[str, tuple[str, ...]],
            note: str = "") -> str:
    """Human: give a task back without counting the attempt it is in (its cause was not the task's).
    IN_PROGRESS → TODO, REVIEWING → TO_REVIEW, BLOCKED → TODO, TO_REVIEW (work kept) or APPROVED (if every
    review of this attempt had approved). Returns the new status."""
    st = task["status"]
    default = {IN_PROGRESS: TODO, REVIEWING: TO_REVIEW, BLOCKED: TODO}
    if st not in default:
        raise TransitionError(f"{task['id']} est {st} : seules les tâches IN_PROGRESS, REVIEWING ou BLOCKED se rendent")
    to = to or default[st]
    if st != BLOCKED and to != default[st]:
        raise TransitionError(f"{task['id']} est {st} : elle ne peut être rendue qu'en {default[st]}")
    if to == TO_REVIEW and st == BLOCKED and not task.get("summary"):
        raise TransitionError(f"{task['id']} n'a jamais été soumise en revue : rien à relire")
    if to == APPROVED:
        approved = [r for r in task.get("reviews") or [] if r.get("attempt") == task["attempt"]]
        if not approved or next_reviewer(task, chains) is not None:
            raise TransitionError(f"{task['id']} : toutes les revues de la tentative {task['attempt']} n'ont pas approuvé")
    if to == TODO:
        task["attempt"] = max(0, task["attempt"] - 1)
    if st == BLOCKED:
        task["review_failures"] = 0
    if note:
        task["feedback"].append({"attempt": task["attempt"], "by": actor, "reason": note, "kind": "note"})
    move(state, task, to, actor, f"rendue sans compter d'essai{' : ' + note[:150] if note else ''}")
    return to


def add_note(state: dict, task: dict, actor: str, note: str) -> None:
    """Human instruction for a task not merged yet: read by its next doer and reviewers."""
    if task["status"] in (MERGED, APPROVED):
        raise TransitionError(f"{task['id']} est {task['status']} : plus d'agent à qui la donner "
                              "(`factory revise` à une barrière, ou `factory followup`)")
    task["feedback"].append({"attempt": task["attempt"], "by": actor, "reason": note, "kind": "note", "at": now_iso()})
    state["events"].append({"at": now_iso(), "task": task["id"], "from": task["status"], "to": task["status"],
                            "by": actor, "note": f"consigne : {note[:150]}"})


def pending_tasks(state: dict) -> list[dict]:
    """Tasks an agent will still work on or review."""
    return [t for t in state["tasks"] if t["status"] not in (MERGED, APPROVED)]


def release_expired(state: dict, lease_minutes: int, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    released = []
    for t in state["tasks"]:
        if t["status"] in CLAIMED and t["claimed_at"]:
            if now - datetime.fromisoformat(t["claimed_at"]) > timedelta(minutes=lease_minutes):
                back = TODO if t["status"] == IN_PROGRESS else TO_REVIEW
                move(state, t, back, "supervisor", f"bail expiré ({t['claimed_by']})")
                released.append(t["id"])
    a = state.get("audit") or {}
    if a.get("status") == RUNNING and a.get("claimed_at"):
        if now - datetime.fromisoformat(a["claimed_at"]) > timedelta(minutes=a.get("lease_minutes") or lease_minutes):
            _audit_event(state, a, PENDING, "supervisor", f"bail expiré ({a['claimed_by']})")
            a["status"], a["claimed_by"], a["claimed_at"] = PENDING, None, None
            released.append(AUDIT_ID)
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
        allow = it.get("allow_protected", [])
        if not isinstance(allow, list) or not all(isinstance(a, str) and a.strip() for a in allow):
            raise PlanError(f"tasks[{i}].allow_protected doit être une liste de chemins ou motifs")
        reviews = it.get("reviews", [])
        if not isinstance(reviews, list) or not all(isinstance(r, str) and r.strip() for r in reviews):
            raise PlanError(f"tasks[{i}].reviews doit être une liste de rôles reviewer")
        title = it.get("title")
        if title is not None and (not isinstance(title, str) or not title.strip()):
            raise PlanError(f"tasks[{i}].title doit être un texte court non vide (ou absent)")
        out.append({"id": tid, "title": " ".join(title.split())[:80] if title else None, "desc": desc.strip(), "done_when": done.strip(), "depends": list(dict.fromkeys(deps)),
                    "checks": checks.strip() if checks else None, "allow_protected": [a.strip() for a in allow],
                    "reviews": list(dict.fromkeys(r.strip() for r in reviews))})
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


def advance(state: dict, task: dict, actor: str) -> list[str]:
    """Open the transition after a merged gate task: phase -> next phase -> plan -> code tasks."""
    if not is_gate(task) or task["status"] != MERGED:
        raise TransitionError(f"{task['id']} : seule une phase ou un plan MERGED peut être lancé")
    if task["expanded"]:
        raise TransitionError(f"{task['id']} : déjà lancé")
    if task["kind"] == PLAN:
        return _expand_plan(state, task, actor)
    names = [ph["name"] for ph in state["phases"]]
    later = state["phases"][names.index(task["kind"]) + 1:]
    inputs = [*task.get("inputs", []), task["artifact"]]
    nxt = phase_task(later[0], task["spec"], inputs) if later else plan_task(task["spec"], inputs)
    if any(t["id"] == nxt["id"] for t in state["tasks"]):
        raise TransitionError(f"tâche {nxt['id']} déjà existante")
    state["tasks"].append(nxt)
    task["expanded"] = True
    state["events"].append({"at": now_iso(), "task": task["id"], "from": MERGED, "to": MERGED, "by": actor,
                            "note": f"phase suivante : {nxt['id']}"})
    return [nxt["id"]]


def revise(state: dict, task: dict, actor: str, note: str) -> None:
    """Human at a gate: send the merged work back to its doer instead of moving on."""
    if not is_gate(task) or task["status"] != MERGED or task["expanded"]:
        raise TransitionError(f"{task['id']} : seule une phase ou un plan en attente de validation peut être retouché")
    task["feedback"].append({"attempt": task["attempt"], "by": actor, "reason": note})
    task["attempt"] = 0
    task["review_failures"] = 0
    move(state, task, TODO, actor, note[:200])


def _expand_plan(state: dict, plan: dict, actor: str) -> list[str]:
    """Plan -> code transition: one code task per plan item, dependencies remapped."""
    existing = {t["id"] for t in state["tasks"]}
    created = []
    for it in plan["output"] or []:
        cid = f"{plan['id']}-{it['id']}"
        if cid in existing:
            raise TransitionError(f"tâche {cid} déjà existante")
        deps = [f"{plan['id']}-{d}" for d in it["depends"]]
        state["tasks"].append(new_task(cid, CODE, it["desc"], it["done_when"], plan["spec"], deps,
                                       parent=plan["id"], checks=it.get("checks"), inputs=plan.get("inputs", []),
                                       allow_protected=it.get("allow_protected", []),
                                       extra_reviews=it.get("reviews", []), title=it.get("title")))
        created.append(cid)
    plan["expanded"] = True
    state["events"].append({"at": now_iso(), "task": plan["id"], "from": MERGED, "to": MERGED, "by": actor,
                            "note": f"plan lancé : {', '.join(created)}"})
    return created


def effective_checks(task: dict, default: str) -> str:
    """Mechanical checks for a code task: its own command if the approved plan set one, else the global one."""
    if task["kind"] != CODE:
        return ""
    return task.get("checks") or default


def integration_checks(task: dict, default: str) -> str:
    """Checks run on the integration after merging a code task. A task whose own checks replace the
    global ones (approved in the plan, e.g. a scaffold without tests yet) is verified with them there too."""
    if task["kind"] != CODE:
        return ""
    return task.get("checks") or default


def path_matches(path: str, pattern: str) -> bool:
    """gitignore-like: a pattern without '/' matches the file name at any depth; otherwise the whole path
    ('*' does not cross '/', '**' does)."""
    pattern = pattern.strip().rstrip("/")
    if "/" not in pattern:
        return fnmatchcase(PurePosixPath(path).name, pattern)
    regex = "".join(".*" if part == "**" else re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
                    for part in re.split(r"(\*\*)", pattern.lstrip("/")))
    return re.fullmatch(regex.replace(".*/", "(?:.*/)?"), path) is not None


def effective_protected(state: dict, configured: tuple[str, ...] | list[str]) -> list[str]:
    """Configured protected paths, plus every path an approved plan let one task create or change:
    the sensors the scaffold sets up are protected from all the other tasks."""
    granted = [p for t in state["tasks"] for p in t.get("allow_protected") or []]
    return list(dict.fromkeys([*configured, *granted]))


def protected_violations(changed: list[str], protected: tuple[str, ...] | list[str],
                         allowed: list[str] | tuple[str, ...]) -> list[str]:
    """Changed files that match a protected pattern without being allowed for the task."""
    return [f for f in changed
            if any(path_matches(f, p) for p in protected) and not any(path_matches(f, a) for a in allowed)]


# Markers that silence a sensor or a test. Added lines only: existing ones are the project's business.
SUPPRESSIONS = [
    ("noqa", r"#\s*noqa\b"),
    ("type: ignore", r"#\s*type:\s*ignore"),
    ("pyright: ignore", r"#\s*pyright:\s*(ignore|basic)"),
    ("mypy: ignore", r"#\s*mypy:\s*ignore"),
    ("pylint: disable", r"#\s*pylint:\s*disable"),
    ("nosec / nosemgrep", r"\bnos(ec|emgrep)\b"),
    ("NOSONAR", r"\bNOSONAR\b"),
    ("coverage exclusion", r"pragma:\s*no\s*cover|(istanbul|c8|v8)\s+ignore"),
    ("eslint-disable", r"eslint-disable"),
    ("ts-ignore / ts-nocheck / ts-expect-error", r"@ts-(ignore|nocheck|expect-error)"),
    ("biome-ignore", r"biome-ignore"),
    ("jscpd:ignore", r"jscpd:ignore"),
    ("skipped test", r"@(pytest\.mark|unittest)\.skip|\bpytest\.skip\(|\bunittest\.skip|\b(it|test|describe)\.(skip|todo)\(|\bx(it|describe|test)\("),
    ("focused test (.only)", r"\b(it|test|describe)\.only\("),
]
_SUPPRESSIONS = [(name, re.compile(rx)) for name, rx in SUPPRESSIONS]


_STRING_TOKENS = {tokenize.STRING, *(getattr(tokenize, n) for n in ("FSTRING_START", "FSTRING_MIDDLE",
                                                                      "FSTRING_END") if hasattr(tokenize, n))}
_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`')


def python_code_lines(source: str) -> dict[int, str] | None:
    """Per line (1-based), the Python source with every string literal (docstrings included) blanked out.
    None if the source does not tokenize."""
    lines = source.splitlines()
    blank = [list(l) for l in lines]
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type not in _STRING_TOKENS:
                continue
            (r1, c1), (r2, c2) = tok.start, tok.end
            for r in range(r1, r2 + 1):
                if r - 1 >= len(blank):
                    break
                row = blank[r - 1]
                start = c1 if r == r1 else 0
                end = c2 if r == r2 else len(row)
                row[start:end] = " " * (end - start)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    return {i + 1: "".join(row) for i, row in enumerate(blank)}


def find_suppressions(added: list[tuple[str, int, str]], skip_dirs: tuple[str, ...] = (),
                      sources: dict[str, str] | None = None) -> list[dict]:
    """Suppression markers among added lines (file, line number, text). Docs are ignored, and so are
    string literals: a checker that handles `# pragma: no cover` is not excluding coverage. `sources`
    maps a path to its full content, so Python strings spanning several lines are recognised too."""
    found, code_by_file = [], {}
    for path, line, text in added:
        if path.endswith(".md") or any(PurePosixPath(path).is_relative_to(d) for d in skip_dirs):
            continue
        if path.endswith(".py") and sources and path in sources:
            if path not in code_by_file:
                code_by_file[path] = python_code_lines(sources[path])
            code = code_by_file[path]
            scanned = code.get(line, "") if code is not None else _QUOTED.sub("", text)
        else:
            scanned = _QUOTED.sub("", text)
        for name, rx in _SUPPRESSIONS:
            if rx.search(scanned):
                found.append({"file": path, "line": line, "marker": name, "text": text.strip()[:200]})
                break
    return found


def format_suppressions(found: list[dict]) -> str:
    return "\n".join(f"- {s['file']}:{s['line']} [{s['marker']}] {s['text']}" for s in found)


def all_merged(state: dict) -> bool:
    return bool(state["tasks"]) and all(t["status"] == MERGED for t in state["tasks"]) and not pending_gates(state)


def final_due(state: dict) -> bool:
    final = state.get("final") or {}
    return bool(final.get("required")) and final.get("status") == PENDING and all_merged(state)


def record_final(state: dict, ok: bool, output: str, command: str, max_fixes: int, actor: str) -> str | None:
    """Outcome of the final checks. On failure, create a code task to fix them (at most `max_fixes`),
    then give up: the human looks at it and runs `factory recheck`. Returns the id of the task created."""
    final = state["final"]
    final["output"] = output
    if ok:
        final["status"] = PASSED
        state["events"].append({"at": now_iso(), "task": None, "from": PENDING, "to": PASSED, "by": actor,
                                "note": "checks finaux passés"})
        return None
    if final["fixes"] >= max_fixes:
        final["status"] = FAILED
        state["events"].append({"at": now_iso(), "task": None, "from": PENDING, "to": FAILED, "by": actor,
                                "note": f"checks finaux toujours en échec après {max_fixes} correction(s)"})
        return None
    final["fixes"] += 1
    tid = f"final-{final['fixes']}"
    inputs = [t["artifact"] for t in state["tasks"] if is_phase(t)]
    state["tasks"].append(new_task(
        tid, CODE,
        desc=f"Every task is merged, but the final checks `{command}` fail on the integration branch. "
             f"Find the root cause and fix the code (never the checks, never by skipping tests).\n\n"
             f"Output of the failing run:\n```\n{output}\n```",
        done_when=f"`{command}` passes; no check, threshold or test was weakened or skipped.",
        spec=state["goal"]["spec"], checks=command, inputs=inputs,
    ))
    state["events"].append({"at": now_iso(), "task": tid, "from": None, "to": TODO, "by": actor,
                            "note": "checks finaux en échec : tâche de correction créée"})
    return tid


def recheck(state: dict, actor: str) -> None:
    """Human: run the final checks again (after fixing the integration by hand, for instance)."""
    final = state.get("final") or {}
    if not final.get("required"):
        raise TransitionError("aucun check final configuré pour ce run")
    if final["status"] == PENDING:
        raise TransitionError("les checks finaux sont déjà en attente")
    final["status"], final["fixes"] = PENDING, 0
    state["events"].append({"at": now_iso(), "task": None, "from": FAILED, "to": PENDING, "by": actor,
                            "note": "checks finaux relancés"})


def _finding_key(*parts: str) -> str:
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:16]


def _merged_at(state: dict) -> dict[str, str]:
    """Time each task last became MERGED (events in order, ISO timestamps compare as strings)."""
    out: dict[str, str] = {}
    for e in state.get("events") or []:
        if e.get("to") == MERGED and e.get("from") != MERGED and e.get("task"):
            out[e["task"]] = e["at"]
    return out


def _audit_runs(state: dict) -> list[tuple[str, dict]]:
    """Every audit report, past ones included, with its label (audit, audit-2…)."""
    audits = [a for a in [*(state.get("past_audits") or []), state.get("audit") or {}]
              if a.get("after_tasks") is not None]
    return [(AUDIT_ID if k == 0 else f"{AUDIT_ID}-{k + 1}", a) for k, a in enumerate(audits)]


def _audit_times(state: dict) -> dict[str, str]:
    """Time each audit report was retained. Reports without findings are not kept, so the most recent
    DONE events go with the most recent reports."""
    done = [e["at"] for e in state.get("events") or [] if e.get("task") == AUDIT_ID and e.get("to") == DONE]
    return dict(zip([lab for lab, _ in _audit_runs(state)][::-1], done[::-1]))


def _collect_findings(state: dict, merged: set[str] | None = None, audit_labels: set[str] | None = None,
                      legacy_order: bool = False) -> list[dict]:
    """Non-blocking findings of the approvals that led to each merge, and the audit reports, each with a
    stable `key` (source, attempt, role, file, text: it never depends on where it sits in a list).
    `merged`/`audit_labels`: the sources to take (default: those merged / retained now). `legacy_order`: the
    order of the former numbering (task list order, audits at the position they ran): used only to migrate."""
    merged = {t["id"] for t in state["tasks"] if t["status"] == MERGED} if merged is None else merged
    runs = [(lab, a) for lab, a in _audit_runs(state) if audit_labels is None or lab in audit_labels]
    seen: dict[str, int] = {}
    out: list[dict] = []

    def add(key: str, task: str, role: str, severity: str, file: str, issue: str, fix: str) -> None:
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:                   # the same text twice in one review: still two findings
            key = f"{key}-{seen[key]}"
        out.append({"key": key, "task": task, "role": role, "severity": severity, "file": file,
                    "issue": issue.strip(), "fix": fix.strip()})

    def add_audit(label: str, a: dict) -> None:
        role = a.get("role") or "security-auditor"
        for f in a.get("findings") or []:
            ident = f.get("fingerprint") or _finding_key(f["file"], f["issue"].strip())
            add(_finding_key(AUDIT_ID, a.get("run_dir") or label, ident), label, role, f["severity"], f["file"],
                f["issue"], f["fix"])

    def add_task(t: dict) -> None:
        for r in t.get("reviews") or []:
            if r.get("attempt") != t["attempt"]:
                continue        # approvals of an earlier attempt (merge undone by the integration checks)
            for f in r.get("findings") or []:
                if f.get("severity", "major") != "minor":
                    continue
                add(_finding_key(t["id"], str(t["attempt"]), r["role"], f.get("file") or "", f["issue"].strip()),
                    t["id"], r["role"], "minor", f.get("file") or "", f["issue"], f.get("fix") or "")

    if legacy_order:
        for i, t in enumerate(state["tasks"]):
            for lab, a in runs:
                if a["after_tasks"] == i:
                    add_audit(lab, a)
            if t["id"] in merged:
                add_task(t)
        for lab, a in runs:
            if a["after_tasks"] >= len(state["tasks"]):
                add_audit(lab, a)
        return out
    # order of appearance: merges and audits by time (a source without a time comes last, in list order)
    when, audit_at = _merged_at(state), _audit_times(state)
    sources = [(when.get(t["id"], "~"), i, "t", t) for i, t in enumerate(state["tasks"]) if t["id"] in merged]
    sources += [(audit_at.get(lab, "~"), len(state["tasks"]) + k, "a", (lab, a)) for k, (lab, a) in enumerate(runs)]
    for _, _, kind, src in sorted(sources, key=lambda x: (x[0], x[1])):
        add_task(src) if kind == "t" else add_audit(*src)
    return out


def number_findings(state: dict) -> None:
    """Give every finding that has none yet the next number, once and for all (stored in the state). Called
    under the state lock whenever findings may appear (merge, audit) or be decided on (followup, dismiss)."""
    _migrate_findings(state)
    numbers = state["finding_numbers"]
    nxt = max(numbers.values(), default=0) + 1
    for f in _collect_findings(state):
        if f["key"] not in numbers:
            numbers[f["key"]] = nxt
            nxt += 1


def _legacy_numbers(state: dict, upto: int) -> dict[int, str]:
    """The numbers the former numbering showed just before event `upto`: tasks merged then, in list order."""
    status: dict[str, str] = {}
    for e in state["events"][:upto]:
        if e.get("task") and e.get("to"):
            status[e["task"]] = e["to"]
    merged = {tid for tid, st in status.items() if st == MERGED}
    at = state["events"][upto]["at"] if upto < len(state["events"]) else "~"
    audits = {lab for lab, t in _audit_times(state).items() if t <= at}
    found = _collect_findings(state, merged=merged, audit_labels=audits, legacy_order=True)
    return {n: f["key"] for n, f in enumerate(found, 1)}


def _decision_event(state: dict, d: dict) -> int | None:
    """Index of the event a decision recorded when it was taken (dismissal or follow-up creation)."""
    nums = ", ".join(f"#{n}" for n in d["findings"])
    for i, e in enumerate(state.get("events") or []):
        if "id" in d:
            if e.get("task") == d["id"] and e.get("from") is None:
                return i
        elif e.get("task") is None and e.get("at") == d.get("at") \
                and (e.get("note") or "").startswith(f"remarques écartées : {nums} — "):
            return i
    return None


def _migrate_findings(state: dict) -> None:
    """State written by the former numbering (decisions stored as numbers only): replay each decision against
    the numbers shown when it was taken, freeze the numbers shown now, and say which findings were mislabelled."""
    if "finding_numbers" in state:
        return
    decisions = [*(state.get("dismissed") or []), *(state.get("followups") or [])]
    lost = []
    for d in decisions:
        if "keys" in d:
            continue
        i = _decision_event(state, d)
        shown = _legacy_numbers(state, i) if i is not None else {}
        d["keys"] = [shown[n] for n in d["findings"] if n in shown]
        lost += [n for n in d["findings"] if n not in shown]
    before = {n: f["key"] for n, f in enumerate(_collect_findings(state, legacy_order=True), 1)}
    state["finding_numbers"] = {k: n for n, k in before.items()}
    if not decisions:
        return
    closed_keys = {k for d in decisions for k in d["keys"]}
    closed_then = {n for d in decisions for n in d["findings"]}
    reopened = sorted(n for n, k in before.items() if n in closed_then and k not in closed_keys)
    reclosed = sorted(n for n, k in before.items() if n not in closed_then and k in closed_keys)
    note = "numérotation des remarques figée (FE-027)"
    if reopened:
        note += " ; affichées à tort comme traitées, rouvertes : " + ", ".join(f"#{n}" for n in reopened)
    if reclosed:
        note += " ; déjà traitées sous un autre numéro, refermées : " + ", ".join(f"#{n}" for n in reclosed)
    if lost:
        note += " ; décisions dont la remarque est introuvable : " + ", ".join(f"#{n}" for n in sorted(set(lost)))
    state["events"].append({"at": now_iso(), "task": None, "from": None, "to": None, "by": "factory", "note": note})


def minor_findings(state: dict) -> list[dict]:
    """Non-blocking findings (approvals of merged work, audit reports) with their number, given once when the
    finding appears and never changed (FE-027: decisions are stored by `key`, never by position).
    `followup`: the follow-up task created for it, if any; `dismissed`: the reason it was closed, if so."""
    state = json.loads(json.dumps(state)) if "finding_numbers" not in state else state
    _migrate_findings(state)        # read-only callers: in memory (written for real at the next modification)
    numbers = state["finding_numbers"]
    handled = {k: f["id"] for f in state.get("followups") or [] for k in f.get("keys") or []}
    dismissed = {k: d["note"] for d in state.get("dismissed") or [] for k in d.get("keys") or []}
    nxt = max(numbers.values(), default=0) + 1
    out = []
    for f in _collect_findings(state):
        n = numbers.get(f["key"])
        if n is None:                   # not numbered yet (read before the next write): after the others
            n, nxt = nxt, nxt + 1
        out.append({"n": n, **f, "followup": handled.get(f["key"]), "dismissed": dismissed.get(f["key"])})
    return sorted(out, key=lambda f: f["n"])


def is_open(finding: dict) -> bool:
    return not finding["followup"] and finding["dismissed"] is None


def _check_open(found: dict[int, dict], numbers: list[int]) -> None:
    unknown = [n for n in numbers if n not in found]
    if not numbers or unknown:
        raise TransitionError(f"remarque(s) inconnue(s) : {unknown or 'aucune choisie'} (voir `factory findings`)")
    closed = [f"#{n} déjà confiée à {found[n]['followup']}" if found[n]["followup"] else f"#{n} déjà écartée"
              for n in numbers if not is_open(found[n])]
    if closed:
        raise TransitionError(", ".join(closed))


def dismiss_findings(state: dict, numbers: list[int], note: str, actor: str) -> None:
    """Human: close minor findings without a task (duplicate, already fixed, accepted risk), with a reason."""
    if not note.strip():
        raise TransitionError("écarter une remarque exige une raison (--note)")
    number_findings(state)
    found = {f["n"]: f for f in minor_findings(state)}
    _check_open(found, numbers)
    chosen = sorted(set(numbers))
    state.setdefault("dismissed", []).append({"findings": chosen, "keys": [found[n]["key"] for n in chosen],
                                              "note": note.strip(), "by": actor, "at": now_iso()})
    state["events"].append({"at": now_iso(), "task": None, "from": None, "to": None, "by": actor,
                            "note": "remarques écartées : " + ", ".join(f"#{n}" for n in chosen) + f" — {note.strip()}"})


def create_followup(state: dict, numbers: list[int], note: str, actor: str) -> str:
    """Human: turn minor findings into one code task. Reopens a finished goal (final checks run again)."""
    number_findings(state)
    findings = {f["n"]: f for f in minor_findings(state)}
    _check_open(findings, numbers)
    followups = state.setdefault("followups", [])
    tid = f"followup-{len(followups) + 1}"
    chosen = [findings[n] for n in sorted(set(numbers))]
    items = "\n".join(f"- #{f['n']} ({f['task']}, {f['role']}, {f['severity']}) {f['file']} {f['issue']}"
                      + (f" -> expected: {f['fix']}" if f["fix"] else "") for f in chosen)
    task = new_task(
        tid, CODE,
        desc="Address these findings that reviewers or the security audit raised on merged work:\n" + items
             + (f"\n\nNote from the human: {note}" if note else ""),
        done_when="Each listed finding is fixed with a regression test where it applies, or argued against "
                  "with evidence in the summary; nothing else changes.",
        spec=state["goal"]["spec"], inputs=[t["artifact"] for t in state["tasks"] if is_phase(t)],
        # the reviewers who raised them check the fix
        extra_reviews=sorted({f["role"] for f in chosen}),
    )
    state["tasks"].append(task)
    followups.append({"id": tid, "findings": [f["n"] for f in chosen], "keys": [f["key"] for f in chosen]})
    final = state.get("final") or {}
    if final.get("required"):
        final["status"], final["fixes"] = PENDING, 0
    state["events"].append({"at": now_iso(), "task": tid, "from": None, "to": TODO, "by": actor,
                            "note": "suivi de remarques mineures : " + ", ".join(f"#{f['n']}" for f in chosen)})
    return tid


def pending_gates(state: dict) -> list[dict]:
    return [t for t in state["tasks"] if is_gate(t) and t["status"] == MERGED and not t["expanded"]]


def goal_complete(state: dict) -> bool:
    final = state.get("final") or {}
    audit = state.get("audit") or {}
    return (all_merged(state) and (not final.get("required") or final.get("status") == PASSED)
            and (not audit.get("required") or audit.get("status") == ACCEPTED))


# ---- provider pauses ----------------------------------------------------------
# A provider that refused an agent (quota, rate limit) is paused for every supervisor using it,
# until its announced reset: no agent of that provider is launched before (`provider_pauses`
# is absent from states created before this existed).

def pause_provider(state: dict, provider: str, until: datetime) -> datetime:
    """Pause `provider` until `until` (an existing later pause wins). Returns the effective end."""
    pauses = state.setdefault("provider_pauses", {})
    current = pauses.get(provider)
    if current and datetime.fromisoformat(current) >= until:
        return datetime.fromisoformat(current)
    pauses[provider] = until.isoformat(timespec="seconds")
    return until


def provider_paused_until(state: dict, provider: str, now: datetime | None = None) -> datetime | None:
    until = (state.get("provider_pauses") or {}).get(provider)
    if not until:
        return None
    until_dt = datetime.fromisoformat(until)
    return until_dt if until_dt > (now or datetime.now(timezone.utc)) else None


def lift_pauses(state: dict, providers: list[str] | None, actor: str) -> list[str]:
    """Human: end provider pauses before their reset (all of them when `providers` is empty). Returns those lifted."""
    pauses = state.get("provider_pauses") or {}
    active = active_pauses(state)
    unknown = [p for p in providers or [] if p not in active]
    if unknown:
        raise TransitionError(f"aucune pause en cours pour : {', '.join(unknown)} "
                              f"(en pause : {', '.join(active) or 'aucun'})")
    lifted = list(providers or active)
    for p in lifted:
        state["events"].append({"at": now_iso(), "task": None, "from": None, "to": None, "by": actor,
                                "note": f"pause du provider {p} levée (prévue jusqu'à {pauses[p]})"})
        del pauses[p]
    return lifted


def active_pauses(state: dict, now: datetime | None = None) -> dict[str, datetime]:
    return {p: u for p in state.get("provider_pauses") or {}
            if (u := provider_paused_until(state, p, now)) is not None}


# ---- final security audit ---------------------------------------------------

def _audit_event(state: dict, audit: dict, to: str, actor: str, note: str) -> None:
    state["events"].append({"at": now_iso(), "task": AUDIT_ID, "from": audit["status"], "to": to, "by": actor,
                            "note": note})


def audit_due(state: dict) -> bool:
    """Everything merged and the final checks green: the code the audit reads is the final one."""
    audit, final = state.get("audit") or {}, state.get("final") or {}
    return (bool(audit.get("required")) and audit.get("status") == PENDING and all_merged(state)
            and (not final.get("required") or final.get("status") == PASSED))


def claim_audit(state: dict, agent_id: str, lease_minutes: int) -> dict | None:
    if not audit_due(state):
        return None
    a = state["audit"]
    _audit_event(state, a, RUNNING, agent_id, "audit de sécurité lancé")
    a.update(status=RUNNING, attempt=a["attempt"] + 1, claimed_by=agent_id, claimed_at=now_iso(),
             lease_minutes=lease_minutes)
    return a


def hand_back_audit(state: dict, agent_id: str, note: str, count: bool = False, max_attempts: int = 3) -> None:
    """Audit not done: back to PENDING; `count`: the attempt is spent (FAILED once they are exhausted)."""
    a = state["audit"]
    if not count:
        a["attempt"] -= 1
    to = FAILED if count and a["attempt"] >= max_attempts else PENDING
    _audit_event(state, a, to, agent_id, note[:200])
    a.update(status=to, claimed_by=None, claimed_at=None)
    if count:
        a.setdefault("errors", []).append({"attempt": a["attempt"], "reason": note})


def record_audit(state: dict, agent_id: str, role: str, run_dir: str, summary: str, complete: bool,
                 findings: list[dict]) -> None:
    """Audit report retained: the run waits for a human to triage it (`factory proceed audit`)."""
    a = state["audit"]
    _audit_event(state, a, DONE, agent_id, f"{len(findings)} résultat(s) à trier")
    a.update(status=DONE, claimed_by=None, claimed_at=None, run_dir=run_dir, summary=summary, complete=complete,
             findings=findings, role=role, after_tasks=len(state["tasks"]))
    number_findings(state)


def accept_audit(state: dict, actor: str) -> None:
    a = state.get("audit") or {}
    if a.get("status") != DONE:
        raise TransitionError(f"aucun audit de sécurité à valider (état : {a.get('status', 'absent')})")
    _audit_event(state, a, ACCEPTED, actor, "audit trié et validé par l'humain")
    a["status"] = ACCEPTED


def rerun_audit(state: dict, actor: str) -> None:
    """Human: audit again (after fixes, or after a failure). Earlier findings keep their numbers."""
    a = state.get("audit")
    if not a or not a.get("required"):     # run created without the audit (or before it existed)
        state["audit"] = new_audit(True)
        state["events"].append({"at": now_iso(), "task": AUDIT_ID, "from": None, "to": PENDING, "by": actor,
                                "note": "audit de sécurité demandé"})
        return
    if a["status"] in (PENDING, RUNNING):
        raise TransitionError(f"l'audit est déjà {'en attente' if a['status'] == PENDING else 'en cours'}")
    if a.get("findings"):
        # keep the previous audit's findings as they were numbered, under their own entry
        state.setdefault("past_audits", []).append({k: a[k] for k in ("run_dir", "summary", "complete", "findings",
                                                                    "after_tasks", "role") if k in a})
    _audit_event(state, a, PENDING, actor, "audit de sécurité relancé")
    a.update(required=True, status=PENDING, attempt=0, findings=[], after_tasks=None, run_dir=None, summary=None)
