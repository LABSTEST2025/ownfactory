"""Human-side operations: init, gates, unblock, status."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
import tomllib
from pathlib import Path

from factory import config, doctor, envfile, errors, gitops, presence, results, tasks
from factory.layout import ARCHIVE_DIRNAME, DIRNAME, SCRATCH_DIRNAME, Layout
from factory.state import Blackboard


class ProjectError(Exception):
    pass


def require_human() -> None:
    """Gate commands are for humans. Weak guard: agents inherit FACTORY_ROLE."""
    if os.environ.get("FACTORY_ROLE"):
        raise ProjectError("commande réservée à l'humain (lancée depuis une session d'agent)")


def init(root: Path, goal: str, config_path: Path | None = None, phases: list[str] | None = None,
         allow_no_checks: bool = False) -> Layout:
    """`phases`: upstream phases of this run (None: every phase the config declares, []: straight to the plan).
    A run without mechanical checks is refused unless `allow_no_checks`: reviews alone are not a floor."""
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

    try:
        envfile.ensure_untracked(root)
    except envfile.EnvFileError as e:
        raise ProjectError(str(e)) from e
    source = config.load(config_path or config.DEFAULT_CONFIG)  # validate before touching anything
    source.select_phases(phases)
    if not source.checks.strip() and not allow_no_checks:
        raise ProjectError("aucun check mécanique configuré ([factory] checks est vide) : renseignez la commande "
                           "du projet (ex. `lefthook run pre-commit --all-files`, `make check`) dans une config "
                           "passée par --config, ou lancez le run sans checks avec --no-checks")
    cfg = config.freeze(config_path or config.DEFAULT_CONFIG, lay.dir)
    try:
        _setup_skills(cfg)
    except ProjectError:
        shutil.rmtree(lay.dir)
        raise
    gitops.add_excludes(root, [f"{DIRNAME}/", f"{ARCHIVE_DIRNAME}/", f"{SCRATCH_DIRNAME}/", results.RESULT_FILE,
                               f"/{envfile.ENV_FILE}"])
    # the factory's template stays in .factory/: an untracked file in the checkout would block the final merge
    # of the integration (which may bring the project's own .env.example)
    shutil.copyfile(config.DEFAULTS_DIR / "env.example", lay.dir / "env.example")
    if not gitops.branch_exists(root, cfg.integration_branch):
        gitops.git(root, "branch", cfg.integration_branch, "HEAD")
    gitops.ensure_worktree(root, lay.integration_wt, cfg.integration_branch, base=cfg.integration_branch)

    selected = [{"name": ph.name, "artifact": ph.artifact, "desc": ph.desc, "done_when": ph.done_when}
                for ph in cfg.select_phases(phases)]
    state = tasks.new_state(str(goal_rel), selected, final_checks=bool(cfg.final_checks.strip()),
                            audit=cfg.audit.enabled)
    state["tasks"].append(tasks.first_task(state))
    Blackboard(lay.state).create(state)
    return lay


def _setup_skills(cfg: config.Config) -> None:
    for rel, cmd in cfg.skills_setup.items():
        p = subprocess.run(["bash", "-c", cmd], cwd=cfg.base_dir / rel, capture_output=True, text=True)
        if p.returncode != 0:
            out = "\n".join((p.stdout + p.stderr).strip().splitlines()[-20:])
            raise ProjectError(f"installation du skill {rel} échouée (`{cmd}`) :\n{out}")


def stale_integration(root: Path, config_path: Path | None) -> int:
    """Commits of an existing integration branch that HEAD lacks: `init` would reuse an old run's work."""
    try:
        branch = config.load(config_path or config.DEFAULT_CONFIG).integration_branch
    except config.ConfigError:
        return 0
    if not gitops.branch_exists(root, branch):
        return 0
    out = gitops.git(root, "rev-list", "--count", f"HEAD..{branch}", check=False).stdout.strip()
    return int(out) if out.isdigit() else 0


def _flatten(d: dict, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out |= _flatten(v, key + ".")
        else:
            out[key] = v
    return out


def _short(v: object) -> str:
    text = repr(v)
    return text if len(text) <= 70 else text[:67] + "…"


def reconfigure(root: Path, config_path: Path, dry_run: bool = False) -> list[str]:
    """Human: replace the run's frozen configuration (providers, models, timeouts, pool, contracts, skills…).
    Supervisors take it between two tasks. What the run is built on cannot change: integration branch,
    documents directory, phases."""
    require_human()
    lay = Layout(root)
    old = config.load(lay.config)
    tmp = lay.dir / ".reconfigure"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        new = config.freeze(config_path, tmp)
        fixed = [("integration_branch", old.integration_branch, new.integration_branch),
                 ("pipeline.docs_dir", old.docs_dir, new.docs_dir),
                 ("phases", [(p.name, p.artifact) for p in old.phases.values()],
                  [(p.name, p.artifact) for p in new.phases.values()])]
        bad = [f"{name} : {_short(a)} → {_short(b)}" for name, a, b in fixed if a != b]
        if bad:
            raise ProjectError("changements impossibles en cours de run (`factory clean` puis `init`) :\n  "
                               + "\n  ".join(bad))
        before = _flatten(tomllib.loads(lay.config.read_text(encoding="utf-8")))
        after = _flatten(tomllib.loads((tmp / "config.toml").read_text(encoding="utf-8")))
        changes = [f"{k} : {_short(before[k])} → {_short(after[k])}" for k in sorted(before.keys() & after.keys())
                   if before[k] != after[k]]
        changes += [f"{k} : ajouté {_short(after[k])}" for k in sorted(after.keys() - before.keys())]
        changes += [f"{k} : retiré" for k in sorted(before.keys() - after.keys())]
        for rel in new.referenced_files():
            if not (lay.dir / rel).is_file() or (lay.dir / rel).read_bytes() != (tmp / rel).read_bytes():
                changes.append(f"{rel} : modifié")
        live = {r["role"] for r in presence.records(lay.agents) if r["alive"]}
        gone = sorted(live - set(new.roles))
        if gone:
            changes.append(f"⚠ rôle(s) supprimé(s) dont des superviseurs tournent : {', '.join(gone)} (ils s'arrêteront)")
        if not changes:
            return ["aucun changement"]
        if dry_run:
            return ["changements (non appliqués) :", *(f"  {c}" for c in changes)]
        _setup_skills(new)
        history = lay.dir / "config-history"
        history.mkdir(exist_ok=True)
        shutil.copyfile(lay.config, history / f"{time.strftime('%Y%m%d-%H%M%S')}.toml")
        for rel in new.referenced_dirs():          # skills: replaced whole (an agent running keeps its copy open)
            dest = lay.dir / rel
            shutil.rmtree(dest, ignore_errors=True)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(tmp / rel), dest)
        for rel in new.referenced_files():
            dest = lay.dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp / rel, dest)
        os.replace(tmp / "config.toml", lay.config)   # last: supervisors reload on its change
        with Blackboard(lay.state).modify() as s:
            s["events"].append({"at": tasks.now_iso(), "task": None, "from": None, "to": None, "by": "human",
                                "note": f"configuration remplacée ({len(changes)} changement(s)) depuis {config_path}"})
        return ["configuration remplacée ; les superviseurs la prennent entre deux tâches "
                "(un agent en cours finit avec l'ancienne) :", *(f"  {c}" for c in changes)]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sync_base(root: Path, ref: str | None, run_checks: bool = True, force: bool = False) -> str:
    """Human: bring commits made outside the factory (skills, agent config, fixes on the main branch) into
    the integration branch, checked like any merge. Task worktrees get them at their next attempt."""
    require_human()
    from factory.supervisor import Supervisor     # late: the supervisor module is heavy and imports much
    lay = Layout(root)
    ref = ref or gitops.git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    cfg = config.load(lay.config)
    sup = Supervisor(root, next(iter(cfg.roles)), "humain-sync-base")
    try:
        merged = sup.merge_base(ref, run_checks, force)
    finally:
        sup.close()
    return (f"{ref} est déjà dans {cfg.integration_branch}" if not merged else
            f"{ref} mergé dans {cfg.integration_branch} ({merged[:12]})"
            + (" ; checks d'intégration passés" if run_checks and cfg.integration_checks else "")
            + " ; les tâches le recevront à leur prochaine tentative")


def proceed(root: Path, task_id: str) -> list[str]:
    """Human gate: validate a merged phase or plan and open the next step."""
    require_human()
    bb = Blackboard(Layout(root).state)
    with bb.modify() as s:
        if task_id == tasks.AUDIT_ID:
            tasks.accept_audit(s, "human")
            return []
        return tasks.advance(s, tasks.get(s, task_id), "human")


def audit(root: Path) -> None:
    """Human: (re)run the final security audit on the next supervisor round of its role."""
    require_human()
    with Blackboard(Layout(root).state).modify() as s:
        tasks.rerun_audit(s, "human")


def revise(root: Path, task_id: str, note: str) -> None:
    """Human gate: send a merged phase or plan back to its doer with a note instead of validating it."""
    require_human()
    bb = Blackboard(Layout(root).state)
    with bb.modify() as s:
        tasks.revise(s, tasks.get(s, task_id), "human", note)


def recheck(root: Path) -> None:
    """Human: run the final checks again on the next supervisor round."""
    require_human()
    with Blackboard(Layout(root).state).modify() as s:
        tasks.recheck(s, "human")


def followup(root: Path, numbers: list[int], note: str = "") -> str:
    """Human: turn minor findings (numbers from `factory findings`) into one follow-up code task."""
    require_human()
    with Blackboard(Layout(root).state).modify() as s:
        return tasks.create_followup(s, numbers, note, "human")


def dismiss(root: Path, numbers: list[int], note: str) -> None:
    """Human: close minor findings without a follow-up task, with the reason."""
    require_human()
    with Blackboard(Layout(root).state).modify() as s:
        tasks.dismiss_findings(s, numbers, note or "", "human")


def findings_text(root: Path, verbose: bool = False, open_only: bool = False) -> str:
    found = tasks.minor_findings(Blackboard(Layout(root).state).read())
    if open_only:
        found = [f for f in found if tasks.is_open(f)]
    if not found:
        return "Aucune remarque mineure."
    lines = []
    for f in found:
        head = f"#{f['n']:<3} {f['task']:<16} {f['role']:<17} {f['severity']:<10} {f['file']}"
        status = (f"  → {f['followup']}" if f["followup"]
                  else f"  ✗ écartée : {f['dismissed']}" if f["dismissed"] is not None else "")
        if verbose:
            lines += [head + status, f"     {f['issue']}"] + ([f"     correction : {f['fix']}"] if f["fix"] else [])
        else:
            lines.append(f"{head}{status}  {f['issue'].splitlines()[0][:100]}")   # status first: visible when cut
    lines.append("\nEn faire une tâche : `factory followup N [N…] [--note \"…\"]`"
                 "\nLes écarter     : `factory findings --dismiss N [N…] --note \"raison\"`")
    return "\n".join(lines)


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


ENV_BLOCKS = ("post_worktree a échoué", "création du worktree impossible")   # worktree to rebuild on release
TARGETS = {"work": tasks.TODO, "review": tasks.TO_REVIEW, "approved": tasks.APPROVED}


def release(root: Path, task_id: str, to: str | None = None, note: str = "", fresh_worktree: bool = False,
            drop_result: bool = False) -> list[str]:
    """Human: give a task back without counting its attempt (see tasks.release). Returns what was done."""
    require_human()
    lay = Layout(root)
    cfg = config.load(lay.config)
    bb = Blackboard(lay.state)
    t = tasks.get(bb.read(), task_id)
    status, holder = t["status"], t["claimed_by"]
    target = TARGETS[to] if to else None
    if fresh_worktree and (target in (tasks.TO_REVIEW, tasks.APPROVED) or status == tasks.REVIEWING):
        raise ProjectError("--fresh-worktree ne vaut que pour un retour au travail (TODO) : la revue lit le worktree")
    wt = lay.task_wt(task_id)
    report = []
    if status in tasks.CLAIMED:
        if holder and presence.is_alive(lay.agents, holder):
            raise ProjectError(f"{task_id} est détenue par {holder}, qui tourne : `factory stop --id {holder}` la rend "
                               f"sans compter d'essai (ou `factory note {task_id} --restart -m \"…\"`)")
        written = [r for r in (wt / results.RESULT_FILE, lay.result_stash(task_id)) if r.exists()]
        if written and not drop_result:
            raise ProjectError(f"l'agent de {task_id} a fini et écrit son résultat : `factory resume {task_id}` le traite "
                               "(checks, revue) ; `--drop-result` pour le jeter et refaire le travail")
        for r in written:
            r.unlink()
        if wt.exists():
            if status == tasks.IN_PROGRESS:
                gitops.commit_all(wt, f"{task_id}: travail interrompu (tâche rendue par l'humain)")
            else:
                gitops.discard_changes(wt)
    with bb.modify() as s:
        t = tasks.get(s, task_id)
        if (t["status"], t["claimed_by"]) != (status, holder):
            raise ProjectError(f"{task_id} a changé entre-temps ({t['status']}) : relancez la commande")
        reason = t["feedback"][-1]["reason"] if t["feedback"] else ""
        new = tasks.release(s, t, target, "human", cfg.reviews, note)
        report.append(f"{task_id} : {status} → {new}, tentative {t['attempt']} (non comptée)")
        env_block = status == tasks.BLOCKED and reason.startswith(ENV_BLOCKS)
        if new == tasks.TODO and (fresh_worktree or env_block) and wt.exists():
            gitops.remove_worktree(root, wt)      # under the state lock: no supervisor can claim it meanwhile
            report.append("worktree supprimé (branche gardée) : recréé, avec post_worktree, à la prochaine tentative")
    return report


def note(root: Path, task_ids: list[str], text: str, all_pending: bool = False, global_: bool = False,
         restart: bool = False) -> list[str]:
    """Human instruction: for given tasks, every task still pending, and/or every task of the run (notes.md)."""
    require_human()
    if not text.strip():
        raise ProjectError("consigne vide")
    if not (task_ids or all_pending or global_):
        raise ProjectError("préciser des tâches, --all-pending ou --global")
    lay = Layout(root)
    report = []
    if global_:
        with open(lay.notes, "a", encoding="utf-8") as fh:
            fh.write(f"- ({time.strftime('%Y-%m-%d %H:%M')}) {text.strip()}\n")
        report.append(f"consigne ajoutée à {lay.notes.relative_to(root)} : lue par chaque agent à son prochain appel")
    targets: list[dict] = []
    if task_ids or all_pending:
        with Blackboard(lay.state).modify() as s:
            chosen = tasks.pending_tasks(s) if all_pending else [tasks.get(s, tid) for tid in task_ids]
            for t in chosen:
                tasks.add_note(s, t, "human", text.strip())
            targets = [{"id": t["id"], "status": t["status"], "claimed_by": t["claimed_by"]} for t in chosen]
        report.append(f"consigne ajoutée à {len(targets)} tâche(s) : {', '.join(t['id'] for t in targets) or '-'}")
    if restart:
        running = {r["id"]: r for r in presence.records(lay.agents) if r["alive"]}
        for t in targets:
            if t["status"] not in tasks.CLAIMED:
                continue
            rec = running.get(t["claimed_by"])
            if rec and rec.get("task") == t["id"] and rec.get("agent_pid"):
                os.kill(rec["pid"], signal.SIGUSR1)
                report.append(f"{t['id']} : agent de {t['claimed_by']} coupé, tâche relancée avec la consigne "
                              "(tentative non comptée)")
            elif rec:
                report.append(f"{t['id']} : {t['claimed_by']} traite déjà le résultat de son agent ; la consigne "
                              "servira à la prochaine tentative")
            else:
                report.append(f"{t['id']} : superviseur {t['claimed_by']} absent : `factory release {t['id']}` "
                              f"ou `factory resume {t['id']}`")
    return report


def unpause(root: Path, providers: list[str]) -> list[str]:
    """Human: lift provider pauses (credits reloaded, plan changed) before their announced reset."""
    require_human()
    with Blackboard(Layout(root).state).modify() as s:
        return tasks.lift_pauses(s, providers, "human")


ARCHIVED = ("state.json", "config.toml", "contracts", "logs", "errors", "notes.md", "config-history",
            "supervisors.log", "supervisors.log.1")


def clean(root: Path, integration: bool = False, force: bool = False, discard_integration: bool = False) -> list[str]:
    """End of run: remove worktrees and task branches, archive .factory/ so a new `init` can start.

    Refuses an unfinished run (or one with claimed tasks) unless `force`. The integration branch
    is only deleted on request and only once merged into the current branch, whatever `force` says.
    """
    require_human()
    lay = Layout(root)
    if not lay.state.exists():
        raise ProjectError(f"aucun run à nettoyer ({lay.state} absent)")
    cfg = config.load(lay.config)
    s = Blackboard(lay.state).read()
    live = [r["id"] for r in presence.records(lay.agents) if r["alive"]]
    if live:
        raise ProjectError(f"superviseurs encore actifs : {', '.join(live)} — `factory stop` d'abord")
    if discard_integration and not force:
        raise ProjectError("--discard-integration abandonne le travail de la branche d'intégration : exige --force")
    if not force:
        if not tasks.goal_complete(s):
            pending = [f"{t['id']} ({t['status']})" for t in s["tasks"] if t["status"] != tasks.MERGED]
            raise ProjectError("objectif non terminé : " + ", ".join(pending)
                               + " — utilisez --force pour abandonner le run (le travail non mergé est perdu)")
        # (a complete goal has no claimed task, so no supervisor can still be working)
    integ = cfg.integration_branch
    if integration and not discard_integration and gitops.branch_exists(root, integ) and not gitops.is_ancestor(root, integ, "HEAD"):
        raise ProjectError(f"{integ} n'est pas mergée dans la branche courante : "
                           f"`git merge {integ}` d'abord (ou supprimez-la vous-même)")

    report = []
    for wt in gitops.worktrees_under(root, lay.worktrees):
        gitops.remove_worktree(root, wt)
        report.append(f"worktree supprimé : {wt.name}")
    gitops.git(root, "worktree", "prune")
    for t in s["tasks"]:
        branch = lay.task_branch(t["id"])
        if not gitops.branch_exists(root, branch):
            continue
        lost = t["status"] != tasks.MERGED and not gitops.is_ancestor(root, branch, integ)
        gitops.git(root, "branch", "-D", branch)
        report.append(f"branche supprimée : {branch}" + ("  ⚠ travail non mergé abandonné" if lost else ""))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive = root / ARCHIVE_DIRNAME / stamp
    archive.mkdir(parents=True)
    if discard_integration and gitops.branch_exists(root, integ):
        sha = gitops.git(root, "rev-parse", integ).stdout.strip()
        keep = f"refs/factory-archive/{stamp}"
        gitops.git(root, "update-ref", keep, sha)     # recoverable: `git branch <nom> {keep}`
        (archive / "integration.ref").write_text(f"{integ} {sha}\n{keep}\n")
        gitops.git(root, "branch", "-D", integ)
        report.append(f"branche supprimée : {integ} (non mergée ; récupérable : `git branch {integ} {keep}`)")
    elif integration and gitops.branch_exists(root, integ):
        gitops.git(root, "branch", "-d", integ)
        report.append(f"branche supprimée : {integ}")

    for name in ARCHIVED:
        if (lay.dir / name).exists():
            shutil.move(str(lay.dir / name), archive / name)
    shutil.rmtree(lay.dir)
    gitops.add_excludes(root, [f"{ARCHIVE_DIRNAME}/"])
    report.append(f"run archivé dans {archive.relative_to(root)} (état, logs, erreurs, config)")
    return report


def _waiting(state: dict, task: dict) -> str:
    """What a TODO task waits for: its unmerged dependencies, or nothing (`prête`)."""
    if task["status"] != tasks.TODO:
        return "-"
    deps = tasks.waiting_on(state, task)
    text = ", ".join(deps) if deps else "prête"
    return text if len(text) <= 24 else text[:21] + "…"


def graph_text(root: Path) -> str:
    """Remaining tasks by dependency level, and the critical path."""
    s = Blackboard(Layout(root).state).read()
    levels = tasks.remaining_levels(s)
    if not levels:
        return "Toutes les tâches sont mergées."
    path = tasks.critical_path(s)
    labels = tasks.titles(s)
    lines = [f"Reste : {len(levels)} tâche(s). Chemin critique ({len(path)}) : {' → '.join(path)}"]
    for lvl in range(max(levels.values()) + 1):
        ids = [t for t in levels if levels[t] == lvl]
        lines.append("")
        lines.append("Niveau 0 — rien à attendre :" if lvl == 0 else f"Niveau {lvl} — après le niveau {lvl - 1} :")
        for tid in ids:
            t = tasks.get(s, tid)
            mark = "★" if tid in path else " "
            who = f" ({t['claimed_by']})" if t["claimed_by"] else ""
            deps = tasks.waiting_on(s, t)
            wait = f" ← {', '.join(deps)}" if deps else ""
            lines.append(f" {mark} {tid:<28} {t['status']:<12}{who}{wait}\n     {labels[tid][:90]}")
    lines.append("\n★ : chemin critique (chaque tâche y attend la précédente)")
    return "\n".join(lines)


def _hhmm(stamp: str | None) -> str:
    """`2026-11-14T13:55:02+0100` → `13:55:02` (the day is today's, nearly always)."""
    return stamp[11:19] if stamp and len(stamp) >= 19 else (stamp or "?")


def supervisors_lines(root: Path) -> list[str]:
    recs = presence.records(Layout(root).agents)
    if not recs:
        return ["Superviseurs : aucun (`factory up`)"]
    lines = ["Superviseurs :"]
    for r in recs:
        if not r["alive"]:
            what = (f"mort sans s'arrêter proprement (vu {r.get('seen_at', '?')}) : `factory up` ou "
                    f"`factory agent {r.get('role')} --id {r['id']}` reprend ses tâches")
        elif r.get("agent_pid"):
            what = f"{r.get('task')} : agent pid {r['agent_pid']} depuis {r.get('agent_since', '?')}"
        elif r.get("activity"):      # installation, checks, merge, wait for a lock or a slot (FE-028)
            tid = r.get("activity_task") or r.get("task")
            what = (f"{tid} : " if tid else "") + f"{r['activity']} depuis {_hhmm(r.get('activity_since'))}"
        elif r.get("task"):
            what = f"{r['task']} : traitement (checks, revue, merge)"
        elif r.get("paused_until"):
            what = f"provider en pause jusqu'à {r['paused_until']}"
        else:
            what = "en attente de travail"
        stop = " — s'arrêtera après sa tâche" if r["alive"] and r.get("stop_requested") else ""
        lines.append(f"  {r['id']:<14} {r.get('role', '?'):<12} pid {r.get('pid', '?'):<8} {what}{stop}")
    return lines


def status_text(root: Path) -> str:
    s = Blackboard(Layout(root).state).read()
    lines = [f"Objectif : {s['goal']['spec']}", ""]
    if s.get("phases"):
        lines.insert(1, "Phases : " + " → ".join([ph["name"] for ph in s["phases"]] + ["plan", "code"]))
    agents_dir = Layout(root).agents
    width = max([14, *(len(t["id"]) + 1 for t in s["tasks"])])
    lines.append(f"{'ID':<{width}} {'TYPE':<12} {'STATUT':<12} {'ESSAI':<5} {'AGENT':<14} {'ATTEND':<24} TITRE")
    labels = tasks.titles(s)
    for t in s["tasks"]:
        desc = labels[t["id"]][:60]
        agent = t["claimed_by"] or "-"
        if t["claimed_by"] and not presence.is_alive(agents_dir, t["claimed_by"]):
            desc = f"[superviseur absent : rendue à son redémarrage ou à la fin du bail] {desc}"
        lines.append(f"{t['id']:<{width}} {t['kind']:<12} {t['status']:<12} {t['attempt']:<5} {agent:<14} "
                     f"{_waiting(s, t):<24} {desc}")
    lines += ["", *supervisors_lines(root)]
    try:
        warning = doctor.memory_warning(config.load(Layout(root).config))
    except config.ConfigError:
        warning = None
    if warning:
        lines.append(f"\n⚠ {warning}")
    for provider, until in tasks.active_pauses(s).items():
        lines.append(f"\n⏸ Provider {provider} en pause jusqu'à {until:%Y-%m-%d %H:%M} UTC (limite atteinte) :"
                     f" ses superviseurs ne lancent aucun agent d'ici là (`factory unpause {provider}` pour reprendre"
                     " plus tôt)")
    for t in tasks.pending_gates(s):
        what = f"Phase {t['id']} approuvée et mergée : relisez {t['artifact']}" if tasks.is_phase(t) \
            else f"Plan {t['id']} approuvé et mergé : relisez-le"
        lines.append(f"\n→ {what}, puis `factory proceed {t['id']}`"
                     f"\n  ou `factory revise {t['id']} --note \"…\"` pour le faire retoucher")
        overrides = [it for it in t["output"] or [] if it.get("checks")]
        for it in overrides:
            lines.append(f"  ⚠ {it['id']} remplace les checks globaux par : {it['checks']}")
        for it in t["output"] or []:
            if it.get("reviews"):
                lines.append(f"  ⚠ {it['id']} aura des revues supplémentaires : {', '.join(it['reviews'])}")
            if it.get("allow_protected"):
                lines.append(f"  ⚠ {it['id']} pourra modifier des fichiers protégés : {', '.join(it['allow_protected'])}")
    for t in s["tasks"]:
        if t["status"] == tasks.BLOCKED:
            reason = t["feedback"][-1]["reason"] if t["feedback"] else "?"
            lines.append(f"\n✗ {t['id']} BLOCKED : {reason[:300]}\n  puis `factory unblock {t['id']} --note \"...\"`")
    final = s.get("final") or {}
    if final.get("required") and tasks.all_merged(s):
        if final["status"] == tasks.PENDING:
            lines.append("\n… Tout est mergé : checks finaux en attente (lancés par le prochain superviseur)")
        elif final["status"] == tasks.FAILED:
            out = "\n".join((final.get("output") or "").splitlines()[-15:])
            lines.append(f"\n✗ Checks finaux en échec après {final['fixes']} tâche(s) de correction :\n{out}\n"
                         "  corrigez dans .factory/worktrees/_integration (ou la config), puis `factory recheck`")
    audit = s.get("audit") or {}
    if audit.get("required") and tasks.all_merged(s):
        st = audit.get("status")
        if st == tasks.PENDING:
            lines.append("\n… Audit de sécurité final en attente (lancé par le superviseur du rôle auditeur"
                         + (" après les checks finaux)" if (s.get("final") or {}).get("required") else ")"))
        elif st == tasks.RUNNING:
            lines.append(f"\n… Audit de sécurité en cours ({audit.get('claimed_by')}, tentative {audit.get('attempt')})")
        elif st == tasks.DONE:
            n_open = len([f for f in tasks.minor_findings(s) if f["task"] == tasks.AUDIT_ID and tasks.is_open(f)])
            lines.append(f"\n→ Audit de sécurité terminé{'' if audit.get('complete') else ' (PARTIEL)'} : "
                         f"relisez {audit.get('run_dir')}/REPORT.md ({len(audit.get('findings') or [])} résultat(s), "
                         f"{n_open} ouvert(s))\n  triez-les : `factory findings`, puis `factory followup N…` ou "
                         "`factory findings --dismiss N… --note …`\n  enfin `factory proceed audit`")
        elif st == tasks.FAILED:
            last = (audit.get("errors") or [{}])[-1].get("reason", "?")
            lines.append(f"\n✗ Audit de sécurité en échec après {audit.get('attempt')} tentative(s) : {last[:300]}\n"
                         "  corrigez la cause (outil, config, timeout), puis `factory audit`")
    pending = [f for f in tasks.minor_findings(s) if tasks.is_open(f)]
    if pending:
        lines.append(f"\n• {len(pending)} remarque(s) ouverte(s) (revues, audit) : `factory findings`"
                     " (puis `factory followup N…` ou `factory findings --dismiss N…`)")
    n = len(errors.load_all(Layout(root).errors))
    if n:
        lines.append(f"\n⚠ {n} erreur(s) enregistrée(s) dans .factory/errors/ : `factory errors`")
    if tasks.goal_complete(s):
        integ = config.load(Layout(root).config).integration_branch
        docs = [t["artifact"] for t in s["tasks"] if tasks.is_phase(t)]
        if docs:
            lines.append("\nDocuments de phase (mergés avec le code) : " + ", ".join(docs))
        lines.append("\n✓ Objectif terminé : tout est mergé dans la branche d'intégration.\n"
                     f"  relire  : git diff HEAD...{integ}   (code déplié dans .factory/worktrees/_integration)\n"
                     f"  merger  : git merge {integ}\n"
                     "  ranger  : factory clean --integration   (worktrees, branches, archive du run)")
    return "\n".join(lines)
