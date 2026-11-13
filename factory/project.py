"""Human-side operations: init, gates, unblock, status."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from factory import config, envfile, errors, gitops, results, tasks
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
    for rel, cmd in cfg.skills_setup.items():
        p = subprocess.run(["bash", "-c", cmd], cwd=cfg.base_dir / rel, capture_output=True, text=True)
        if p.returncode != 0:
            shutil.rmtree(lay.dir)
            out = "\n".join((p.stdout + p.stderr).strip().splitlines()[-20:])
            raise ProjectError(f"installation du skill {rel} échouée (`{cmd}`) :\n{out}")
    gitops.add_excludes(root, [f"{DIRNAME}/", f"{ARCHIVE_DIRNAME}/", f"{SCRATCH_DIRNAME}/", results.RESULT_FILE,
                               f"/{envfile.ENV_FILE}"])
    if not (root / envfile.EXAMPLE_FILE).exists():
        shutil.copyfile(config.DEFAULTS_DIR / "env.example", root / envfile.EXAMPLE_FILE)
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


ARCHIVED = ("state.json", "config.toml", "contracts", "logs", "errors")


def clean(root: Path, integration: bool = False, force: bool = False) -> list[str]:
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
    if not force:
        if not tasks.goal_complete(s):
            pending = [f"{t['id']} ({t['status']})" for t in s["tasks"] if t["status"] != tasks.MERGED]
            raise ProjectError("objectif non terminé : " + ", ".join(pending)
                               + " — utilisez --force pour abandonner le run (le travail non mergé est perdu)")
        # (a complete goal has no claimed task, so no supervisor can still be working)
    integ = cfg.integration_branch
    if integration and gitops.branch_exists(root, integ) and not gitops.is_ancestor(root, integ, "HEAD"):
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
    if integration and gitops.branch_exists(root, integ):
        gitops.git(root, "branch", "-d", integ)
        report.append(f"branche supprimée : {integ}")

    archive = root / ARCHIVE_DIRNAME / time.strftime("%Y%m%d-%H%M%S")
    archive.mkdir(parents=True)
    for name in ARCHIVED:
        if (lay.dir / name).exists():
            shutil.move(str(lay.dir / name), archive / name)
    shutil.rmtree(lay.dir)
    gitops.add_excludes(root, [f"{ARCHIVE_DIRNAME}/"])
    report.append(f"run archivé dans {archive.relative_to(root)} (état, logs, erreurs, config)")
    return report


def status_text(root: Path) -> str:
    s = Blackboard(Layout(root).state).read()
    lines = [f"Objectif : {s['goal']['spec']}", ""]
    if s.get("phases"):
        lines.insert(1, "Phases : " + " → ".join([ph["name"] for ph in s["phases"]] + ["plan", "code"]))
    lines.append(f"{'ID':<14} {'TYPE':<12} {'STATUT':<12} {'ESSAI':<5} {'AGENT':<14} DESCRIPTION")
    for t in s["tasks"]:
        desc = t["desc"].splitlines()[0][:60]
        lines.append(f"{t['id']:<14} {t['kind']:<12} {t['status']:<12} {t['attempt']:<5} {t['claimed_by'] or '-':<14} {desc}")
    for provider, until in tasks.active_pauses(s).items():
        lines.append(f"\n⏸ Provider {provider} en pause jusqu'à {until:%Y-%m-%d %H:%M} UTC (limite atteinte) :"
                     " ses superviseurs ne lancent aucun agent d'ici là")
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
