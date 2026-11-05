"""Command line: `factory init|status|agent|up|proceed|unblock|validate`."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from factory import config, gitops, project, tasks
from factory.layout import Layout
from factory.state import Blackboard
from factory.supervisor import Supervisor


def _root(arg: str | None) -> Path:
    return gitops.toplevel(Path(arg or os.getcwd()))


def cmd_init(a: argparse.Namespace) -> int:
    root = _root(a.root)
    lay = project.init(root, a.goal, Path(a.config) if a.config else None)
    print(f"Factory initialisée dans {lay.dir}")
    print(f"Configuration figée : {lay.config}")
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
        return 0 if sup.run_once() else 3
    sup.run_forever(poll_s=a.poll)
    return 0


def cmd_up(a: argparse.Namespace) -> int:
    root = _root(a.root)
    cfg = config.load(Layout(root).config)
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, [pkg_parent, os.environ.get("PYTHONPATH")]))}
    procs = []
    for role, n in cfg.pool.items():
        for i in range(1, n + 1):
            cmd = [sys.executable, "-m", "factory", "--root", str(root), "agent", role, "--id", f"{role}-{i}"]
            procs.append(subprocess.Popen(cmd, env=env))
    print(f"{len(procs)} superviseurs lancés. Ctrl-C pour arrêter. Suivi : `factory status`.")
    try:
        codes = [p.wait() for p in procs]
    except KeyboardInterrupt:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait()
        return 130
    return max(codes, default=0)


def cmd_proceed(a: argparse.Namespace) -> int:
    created = project.proceed(_root(a.root), a.plan_id)
    print(f"{len(created)} tâches code créées : {', '.join(created)}")
    return 0


def cmd_unblock(a: argparse.Namespace) -> int:
    project.unblock(_root(a.root), a.task_id, a.note)
    print(f"{a.task_id} remise en TODO avec votre note.")
    return 0


def cmd_validate(a: argparse.Namespace) -> int:
    path = Path(a.config) if a.config else config.DEFAULT_CONFIG
    cfg = config.load(path)
    print(f"OK : {path} — rôles {', '.join(cfg.roles)}, plan_to_code={cfg.plan_to_code}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="factory", description="Software factory multi-agents minimale")
    p.add_argument("--root", help="racine du dépôt cible (défaut : dépôt git courant)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="initialiser la factory pour un objectif")
    s.add_argument("--goal", required=True, help="spec de l'objectif (fichier commité)")
    s.add_argument("--config", help="fichier de configuration (défaut : configuration intégrée)")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("status", help="état des tâches")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("agent", help="lancer un superviseur pour un rôle")
    s.add_argument("role")
    s.add_argument("--id", help="identifiant de l'agent (défaut : <rôle>-1)")
    s.add_argument("--once", action="store_true", help="traiter au plus une tâche puis sortir (code 3 si rien à faire)")
    s.add_argument("--poll", type=float, default=15, help="intervalle d'attente en secondes")
    s.set_defaults(fn=cmd_agent)

    s = sub.add_parser("up", help="lancer tous les superviseurs du [pool]")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("proceed", help="barrière humaine : lancer les tâches code d'un plan approuvé")
    s.add_argument("plan_id")
    s.set_defaults(fn=cmd_proceed)

    s = sub.add_parser("unblock", help="remettre une tâche BLOCKED en TODO avec une note")
    s.add_argument("task_id")
    s.add_argument("--note", required=True)
    s.set_defaults(fn=cmd_unblock)

    s = sub.add_parser("validate", help="valider un fichier de configuration")
    s.add_argument("--config")
    s.set_defaults(fn=cmd_validate)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (config.ConfigError, project.ProjectError, gitops.GitError, tasks.TransitionError, KeyError, ValueError) as e:
        print(f"erreur : {e}", file=sys.stderr)
        return 2
