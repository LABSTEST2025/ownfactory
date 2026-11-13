"""Command line: `factory init|status|errors|findings|followup|audit|agent|up|proceed|revise|recheck|unblock|clean|validate`."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from factory import config, envfile, errors, gitops, project, tasks
from factory.layout import Layout
from factory.state import Blackboard
from factory.supervisor import Supervisor


def _root(arg: str | None) -> Path:
    return gitops.toplevel(Path(arg or os.getcwd()))


def cmd_init(a: argparse.Namespace) -> int:
    root = _root(a.root)
    phases = None if a.phases is None else [p.strip() for p in a.phases.split(",") if p.strip() and p.strip() != "none"]
    lay = project.init(root, a.goal, Path(a.config) if a.config else None, phases, allow_no_checks=a.no_checks)
    s = Blackboard(lay.state).read()
    print(f"Factory initialisée dans {lay.dir}")
    print("Pipeline : " + " → ".join([ph["name"] for ph in s["phases"]] + ["plan", "code"]))
    print(f"Configuration figée : {lay.config}")
    if not (root / envfile.ENV_FILE).exists():
        print(f"Secrets (clés d'API des outils de revue…) : `cp {envfile.EXAMPLE_FILE} {envfile.ENV_FILE}` puis remplissez-le.")
    print("Suite : `factory up` (ou `factory agent <rôle>` dans plusieurs terminaux), puis `factory status`.")
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    root = _root(a.root)
    if a.json:
        print(json.dumps(Blackboard(Layout(root).state).read(), indent=2, ensure_ascii=False))
    else:
        print(project.status_text(root))
    return 0


def cmd_agent(a: argparse.Namespace) -> int:
    sup = Supervisor(_root(a.root), a.role, a.id or f"{a.role}-1")
    if a.once:
        did = sup.run_once()
        return 4 if sup.crashed else 5 if sup.rate_limited else (0 if did else 3)
    sup.run_forever(poll_s=a.poll)
    return 0


def cmd_up(a: argparse.Namespace) -> int:
    root = _root(a.root)
    cfg = config.load(Layout(root).config)
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    # PYTHONUNBUFFERED: through a pipe (`factory up | tee up.log`) Python would hold the supervisors'
    # messages in its buffer for hours.
    env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, [pkg_parent, os.environ.get("PYTHONPATH")])),
                        "PYTHONUNBUFFERED": "1"}
    procs = []
    for role, n in cfg.pool.items():
        for i in range(1, n + 1):
            cmd = [sys.executable, "-m", "factory", "--root", str(root), "agent", role, "--id", f"{role}-{i}"]
            procs.append(subprocess.Popen(cmd, env=env))
    print(f"{len(procs)} superviseurs lancés. Ctrl-C pour arrêter. Suivi : `factory status`.", flush=True)
    try:
        codes = [p.wait() for p in procs]
    except KeyboardInterrupt:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait()
        return 130
    return max(codes, default=0)


def cmd_errors(a: argparse.Namespace) -> int:
    entries = errors.load_all(Layout(_root(a.root)).errors)
    entries = [e for e in entries if (not a.task or e.get("task") == a.task)
               and (not a.kind or e.get("kind") == a.kind) and (not a.family or e.get("family") == a.family)]
    entries = entries[-a.last:] if a.last else entries
    if a.json:
        print(json.dumps(entries, indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print("Aucune erreur enregistrée.")
        return 0
    groups = _grouped(entries, a.verbose)
    for e, n, last in groups:
        repeat = f"×{n} jusqu'à {last.get('at', '?')} : " if n > 1 else ""
        print(f"{e.get('at', '?')}  {e.get('family', '?'):<13} {e.get('kind', '?'):<20} {e.get('task') or '-':<16} "
              f"{repeat}{_headline(e)[:90]}")
        if a.verbose:
            print(f"    à corriger : {e.get('where_to_fix')}")
            if e.get("log"):
                print(f"    log agent  : {e['log']}")
            print(f"    fichier    : {e['file']}")
    if not a.verbose:
        incidents = f" ({len(groups)} incident(s), répétitions regroupées)" if len(groups) < len(entries) else ""
        print(f"\n{len(entries)} erreur(s){incidents}. Détails : `factory errors -v` ou les fichiers de {Layout(_root(a.root)).errors}")
    return 0


def _headline(e: dict) -> str:
    lines = [l for l in errors.strip_ansi(e.get("message") or "").splitlines() if l.strip()] or [""]
    # command output ends with the verdict ("FAILED (failures=1)", "Error: …"): messages shaped
    # "`cmd` :\n<output>" show their last line; other messages lead with it
    return (lines[-1] if e.get("kind") == "checks_failed" or lines[0].rstrip().endswith(":") else lines[0]).strip()


def _grouped(entries: list[dict], verbose: bool) -> list[tuple[dict, int, dict]]:
    """Consecutive repeats of one incident (same task, kind, headline) as (first, count, last); -v keeps them all."""
    groups: list[tuple[dict, int, dict]] = []
    for e in entries:
        if groups and not verbose:
            first, n, _ = groups[-1]
            if (first.get("task"), first.get("kind"), _headline(first)) == (e.get("task"), e.get("kind"), _headline(e)):
                groups[-1] = (first, n + 1, e)
                continue
        groups.append((e, 1, e))
    return groups


def cmd_findings(a: argparse.Namespace) -> int:
    root = _root(a.root)
    if a.dismiss:
        if not a.note:
            raise ValueError("--dismiss exige --note \"raison\" (doublon, déjà corrigé, risque accepté…)")
        project.dismiss(root, a.dismiss, a.note)
        print(f"Remarque(s) écartée(s) : {', '.join(f'#{n}' for n in sorted(set(a.dismiss)))}")
        return 0
    if a.json:
        print(json.dumps(tasks.minor_findings(Blackboard(Layout(root).state).read()), indent=2, ensure_ascii=False))
    else:
        print(project.findings_text(root, verbose=a.verbose, open_only=a.open))
    return 0


def cmd_followup(a: argparse.Namespace) -> int:
    tid = project.followup(_root(a.root), a.numbers, a.note or "")
    print(f"{tid} créée (TODO) : relancez les superviseurs ; les checks finaux repasseront.")
    return 0


def cmd_proceed(a: argparse.Namespace) -> int:
    created = project.proceed(_root(a.root), a.task_id)
    if a.task_id == tasks.AUDIT_ID:
        print("Audit de sécurité validé.")
        return 0
    print(f"{len(created)} tâche(s) créée(s) : {', '.join(created)}")
    return 0


def cmd_audit(a: argparse.Namespace) -> int:
    project.audit(_root(a.root))
    print("Audit de sécurité en attente : le prochain superviseur du rôle auditeur le lance.")
    return 0


def cmd_recheck(a: argparse.Namespace) -> int:
    project.recheck(_root(a.root))
    print("Checks finaux remis en attente : le prochain superviseur les relance.")
    return 0


def cmd_revise(a: argparse.Namespace) -> int:
    project.revise(_root(a.root), a.task_id, a.note)
    print(f"{a.task_id} renvoyée à son agent avec votre note.")
    return 0


def cmd_unblock(a: argparse.Namespace) -> int:
    project.unblock(_root(a.root), a.task_id, a.note)
    print(f"{a.task_id} remise en TODO avec votre note.")
    return 0


def cmd_clean(a: argparse.Namespace) -> int:
    for line in project.clean(_root(a.root), integration=a.integration, force=a.force):
        print(line)
    return 0


def cmd_validate(a: argparse.Namespace) -> int:
    path = Path(a.config) if a.config else config.DEFAULT_CONFIG
    cfg = config.load(path)
    gates = ", ".join(f"{k}:{cfg.gate(k)}" for k in (*cfg.phases, "plan"))
    print(f"OK : {path} — rôles {', '.join(cfg.roles)} ; pipeline {' → '.join(cfg.task_kinds)} ; barrières {gates}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="factory", description="Software factory multi-agents minimale")
    p.add_argument("--root", help="racine du dépôt cible (défaut : dépôt git courant)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="initialiser la factory pour un objectif")
    s.add_argument("--goal", required=True, help="spec de l'objectif (fichier commité)")
    s.add_argument("--config", help="fichier de configuration (défaut : configuration intégrée)")
    s.add_argument("--no-checks", action="store_true",
                   help="accepter un run sans checks mécaniques (déconseillé : seule la revue LLM juge le code)")
    s.add_argument("--phases", help="phases amont de ce run, séparées par des virgules, dans l'ordre du pipeline "
                                    "(défaut : toutes celles de la config ; 'none' : directement le plan)")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("status", help="état des tâches")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("errors", help="incidents enregistrés dans .factory/errors/ (hors rejets du reviewer)")
    s.add_argument("--task", help="filtrer par tâche")
    s.add_argument("--kind", choices=sorted(errors.KINDS), help="filtrer par type")
    s.add_argument("--family", choices=sorted({f for f, _ in errors.KINDS.values()}), help="filtrer par famille")
    s.add_argument("--last", type=int, help="seulement les N dernières")
    s.add_argument("-v", "--verbose", action="store_true", help="où corriger, log de l'agent, fichier")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_errors)

    s = sub.add_parser("findings", help="remarques mineures non bloquantes des revues des tâches mergées")
    s.add_argument("-v", "--verbose", action="store_true", help="texte complet et correction attendue")
    s.add_argument("--open", action="store_true", help="seulement celles ni confiées à un suivi ni écartées")
    s.add_argument("--dismiss", type=int, nargs="+", metavar="N", help="écarter ces remarques sans tâche (exige --note)")
    s.add_argument("--note", help="raison de l'écart (doublon, déjà corrigé, risque accepté…)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_findings)

    s = sub.add_parser("followup", help="faire des remarques mineures (numéros de `factory findings`) une tâche de code")
    s.add_argument("numbers", type=int, nargs="+")
    s.add_argument("--note", help="précision pour l'agent")
    s.set_defaults(fn=cmd_followup)

    s = sub.add_parser("agent", help="lancer un superviseur pour un rôle")
    s.add_argument("role")
    s.add_argument("--id", help="identifiant de l'agent (défaut : <rôle>-1)")
    s.add_argument("--once", action="store_true",
                   help="traiter au plus une tâche puis sortir (code 3 : rien à faire, 4 : erreur interne, "
                        "5 : limite du fournisseur atteinte)")
    s.add_argument("--poll", type=float, default=15, help="intervalle d'attente en secondes")
    s.set_defaults(fn=cmd_agent)

    s = sub.add_parser("up", help="lancer tous les superviseurs du [pool]")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("proceed", help="barrière humaine : valider une phase ou un plan mergé (ou `audit` : l'audit trié)")
    s.add_argument("task_id")
    s.set_defaults(fn=cmd_proceed)

    s = sub.add_parser("revise", help="barrière humaine : renvoyer une phase ou un plan mergé à son agent avec une note")
    s.add_argument("task_id")
    s.add_argument("--note", required=True)
    s.set_defaults(fn=cmd_revise)

    s = sub.add_parser("audit", help="(re)lancer l'audit de sécurité final (après des corrections ou un échec)")
    s.set_defaults(fn=cmd_audit)

    s = sub.add_parser("recheck", help="relancer les checks finaux après un échec (correction manuelle, config)")
    s.set_defaults(fn=cmd_recheck)

    s = sub.add_parser("unblock", help="remettre une tâche BLOCKED en TODO avec une note")
    s.add_argument("task_id")
    s.add_argument("--note", required=True)
    s.set_defaults(fn=cmd_unblock)

    s = sub.add_parser("clean", help="fin de run : supprimer worktrees et branches, archiver .factory/")
    s.add_argument("--integration", action="store_true",
                   help="supprimer aussi la branche d'intégration (seulement si mergée dans la branche courante)")
    s.add_argument("--force", action="store_true", help="nettoyer un run non terminé (le travail non mergé est perdu)")
    s.set_defaults(fn=cmd_clean)

    s = sub.add_parser("validate", help="valider un fichier de configuration")
    s.add_argument("--config")
    s.set_defaults(fn=cmd_validate)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (config.ConfigError, envfile.EnvFileError, project.ProjectError, gitops.GitError, tasks.TransitionError, KeyError, ValueError) as e:
        print(f"erreur : {e}", file=sys.stderr)
        return 2
