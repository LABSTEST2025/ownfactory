"""Command line: `factory init|status|log|doctor|errors|findings|followup|audit|agent|up|stop|proceed|revise|recheck|unblock|release|resume|note|unpause|reconfigure|sync-base|clean|validate`."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from factory import config, doctor, envfile, errors, gitops, presence, project, results, runlog, tasks
from factory.layout import Layout
from factory.state import Blackboard
from factory.supervisor import STOP_SIGNALS, Stopping, Supervisor


def _root(arg: str | None) -> Path:
    return gitops.toplevel(Path(arg or os.getcwd()))


def cmd_init(a: argparse.Namespace) -> int:
    root = _root(a.root)
    phases = None if a.phases is None else [p.strip() for p in a.phases.split(",") if p.strip() and p.strip() != "none"]
    stale = project.stale_integration(root, Path(a.config) if a.config else None)
    if stale:
        print(f"⚠ la branche d'intégration existe déjà et contient {stale} commit(s) absents de HEAD (run précédent ?) : "
              "elle est réutilisée. Pour repartir de zéro : `git branch -D` cette branche avant `factory init`.")
    lay = project.init(root, a.goal, Path(a.config) if a.config else None, phases, allow_no_checks=a.no_checks)
    s = Blackboard(lay.state).read()
    print(f"Factory initialisée dans {lay.dir}")
    print("Pipeline : " + " → ".join([ph["name"] for ph in s["phases"]] + ["plan", "code"]))
    print(f"Configuration figée : {lay.config}")
    if not (root / envfile.ENV_FILE).exists():
        example = envfile.EXAMPLE_FILE if (root / envfile.EXAMPLE_FILE).exists() else f"{lay.dir.name}/env.example"
        print(f"Secrets (clés d'API des outils de revue…) : `cp {example} {envfile.ENV_FILE}` puis remplissez-le.")
    findings = doctor.run(config.load(lay.config), root)
    if doctor.exit_code(findings):
        print("\n" + doctor.report(findings, only_problems=True))
    print("Suite : `factory up` (ou `factory agent <rôle>` dans plusieurs terminaux), puis `factory status`.")
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    root = _root(a.root)
    if a.json:
        print(json.dumps(Blackboard(Layout(root).state).read(), indent=2, ensure_ascii=False))
    elif a.graph:
        print(project.graph_text(root))
    else:
        print(project.status_text(root))
    return 0


def cmd_agent(a: argparse.Namespace) -> int:
    agent_id = presence.check_id(a.id or f"{a.role}-1")
    root = _root(a.root)
    journal = Layout(root).supervisors_log

    def log(line: str) -> None:      # the terminal, and the journal whatever the terminal does (FE-030)
        runlog.append(journal, line)     # first: a closed terminal makes print raise
        print(line, flush=True)

    sup = Supervisor(root, a.role, agent_id, log=log)
    try:
        if not a.once:
            sup.run_forever(poll_s=a.poll)
            return 0
        try:
            sup.start()
            did = sup.run_once()
        except Stopping:
            return 130
        return 4 if sup.crashed else 5 if sup.rate_limited else (0 if did else 3)
    except presence.AlreadyRunning as e:
        print(f"erreur : {e}", file=sys.stderr)
        return 2
    finally:
        sup.close()


def _parse_roles(spec: str, known: dict) -> dict[str, int]:
    """`coder=2,reviewer=1` → {"coder": 2, "reviewer": 1}; a role without a count takes the [pool] one (or 1)."""
    out: dict[str, int] = {}
    for part in filter(None, (p.strip() for p in spec.split(","))):
        role, _, n = part.partition("=")
        role = role.strip()
        if role not in known:
            raise ValueError(f"rôle inconnu : {role} (connus : {', '.join(known)})")
        try:
            out[role] = int(n) if n.strip() else 0
        except ValueError:
            raise ValueError(f"nombre invalide pour {role} : {n!r}") from None
    return out


RESTART_DELAY_S = 10      # a supervisor that died is restarted after this delay (it takes back its tasks)
RESTARTS_PER_HOUR = 5     # beyond, it is left dead: something is wrong (CLI missing, crash loop)


def cmd_up(a: argparse.Namespace) -> int:
    root = _root(a.root)
    lay = Layout(root)
    cfg = config.load(lay.config)
    pool = dict(cfg.pool)
    if a.roles:
        pool = {r: n or pool.get(r) or 1 for r, n in _parse_roles(a.roles, cfg.roles).items()}
    if not a.skip_doctor:
        findings = doctor.run(cfg, root)
        if doctor.exit_code(findings):
            print(doctor.report(findings, only_problems=True), flush=True)
        if doctor.exit_code(findings) == 2:
            print("Corrigez d'abord les erreurs bloquantes (ou `factory up --skip-doctor`).", file=sys.stderr)
            return 2
    def say(msg: str) -> None:
        runlog.append(lay.supervisors_log, runlog.stamp("up", msg.strip()))
        with contextlib.suppress(OSError):    # terminal gone (tmux closed): the journal still has it
            print(msg, flush=True)

    pkg_parent = str(Path(__file__).resolve().parent.parent)
    # PYTHONUNBUFFERED: through a pipe (`factory up | tee up.log`) Python would hold the supervisors'
    # messages in its buffer for hours.
    env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, [pkg_parent, os.environ.get("PYTHONPATH")])),
                        "PYTHONUNBUFFERED": "1"}

    def launch(role: str, agent_id: str) -> subprocess.Popen:
        cmd = [sys.executable, "-m", "factory", "--root", str(root), "agent", role, "--id", agent_id]
        # own session: a Ctrl-C or the SIGHUP of a closed terminal reaches `up` only, which forwards one
        # SIGTERM to each supervisor (a second signal would cut short the result it is processing)
        return subprocess.Popen(cmd, env=env, start_new_session=True)

    running: dict[str, tuple[subprocess.Popen, str]] = {}
    for role, n in pool.items():
        for i in range(1, n + 1):
            agent_id = f"{role}-{i}"
            if presence.is_alive(lay.agents, agent_id):
                say(f"{agent_id} tourne déjà : ignoré")
                continue
            running[agent_id] = (launch(role, agent_id), role)
    if not running:
        print("Aucun superviseur à lancer. Suivi : `factory status`.")
        return 0
    stops = []

    def forward(signum: int, frame: object) -> None:
        stops.append(signum)
        if len(stops) == 1:
            say("\nArrêt : agents en cours coupés, tâches rendues sans perdre d'essai ; un résultat en cours de "
                "traitement est d'abord terminé (Ctrl-C à nouveau pour l'interrompre).")
        for p, _ in running.values():
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)

    old = {sig: signal.signal(sig, forward) for sig in STOP_SIGNALS}
    say(f"{len(running)} superviseur(s) lancé(s) : {', '.join(running)}. Ctrl-C ou `factory stop` pour arrêter. "
        "Suivi : `factory status`, journal : `factory log -f`.")
    codes: list[int] = []
    deaths: dict[str, list[float]] = {}
    due: dict[str, tuple[float, str]] = {}      # agent id -> (when to restart it, role)
    try:
        while running or (due and not stops):
            for agent_id, (p, role) in list(running.items()):
                try:
                    code = p.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    continue
                del running[agent_id]
                codes.append(code)
                # 0: goal done or `stop --after-task`; 2: refused (id taken, bad config): not a death
                if stops or code in (0, 2):
                    continue
                recent = [t for t in deaths.get(agent_id, []) if time.monotonic() - t < 3600] + [time.monotonic()]
                deaths[agent_id] = recent
                if len(recent) > RESTARTS_PER_HOUR:
                    say(f"{agent_id} mort {len(recent)} fois en une heure (code {code}) : plus relancé, voir "
                        "`factory errors`")
                    continue
                say(f"{agent_id} mort (code {code}) : relancé dans {RESTART_DELAY_S:g} s")
                due[agent_id] = (time.monotonic() + RESTART_DELAY_S, role)
            for agent_id, (when, role) in list(due.items()):
                if stops:
                    due.clear()
                elif time.monotonic() >= when:
                    del due[agent_id]
                    if not presence.is_alive(lay.agents, agent_id):
                        running[agent_id] = (launch(role, agent_id), role)
            if not running and due:
                time.sleep(0.5)
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
    return 130 if stops else max(codes, default=0)


def cmd_log(a: argparse.Namespace) -> int:
    path = Layout(_root(a.root)).supervisors_log
    for line in runlog.tail(path, a.lines, a.id):
        print(line)
    if not a.follow:
        if not path.exists() and not path.with_name(path.name + ".1").exists():
            print("Journal vide : aucun superviseur n'a encore tourné avec cette version (`factory up`).")
        return 0
    try:
        for line in runlog.follow(path, a.id):
            print(line, flush=True)
    except KeyboardInterrupt:
        return 0
    return 0


def cmd_stop(a: argparse.Namespace) -> int:
    lay = Layout(_root(a.root))
    targets = [r for r in presence.records(lay.agents) if r["alive"]
               and (not a.id or r["id"] in a.id) and (not a.role or r["role"] in a.role)]
    if not targets:
        print("Aucun superviseur actif ne correspond.")
        return 0
    if a.after_task:
        for r in targets:
            presence.request_stop(lay.agents, r["id"])
        print(f"{', '.join(r['id'] for r in targets)} s'arrêteront après leur tâche en cours.")
        return 0
    for r in targets:
        try:
            os.kill(r["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
    print(f"Arrêt demandé : {', '.join(r['id'] for r in targets)} (agents coupés, tâches rendues sans perdre d'essai)",
          flush=True)
    deadline = time.monotonic() + a.wait
    left = targets
    while left and time.monotonic() < deadline:
        time.sleep(0.5)
        left = [r for r in left if presence.is_alive(lay.agents, r["id"])]
    if left:
        print(f"Encore actifs après {a.wait:g} s (traitement d'un résultat en cours, il se termine) : "
              f"{', '.join(r['id'] for r in left)}. Relancez `factory stop` pour l'interrompre.")
        return 1
    print("Arrêtés.")
    return 0


def cmd_doctor(a: argparse.Namespace) -> int:
    root = _root(a.root)
    lay = Layout(root)
    path = Path(a.config) if a.config else lay.config if lay.config.exists() else config.DEFAULT_CONFIG
    findings = doctor.run(config.load(path), root, do_probe=a.probe)
    print(f"Configuration : {path}")
    print(doctor.report(findings, only_problems=a.quiet))
    return doctor.exit_code(findings)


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


def cmd_release(a: argparse.Namespace) -> int:
    for line in project.release(_root(a.root), a.task_id, a.to, a.note or "", a.fresh_worktree, a.drop_result):
        print(line)
    return 0


def _role_of(lay: Layout, cfg: config.Config, agent_id: str) -> str:
    """Role of a (dead) supervisor: from its registry entry, else from its id (`coder-2` → coder)."""
    for r in presence.records(lay.agents):
        if r["id"] == agent_id and r.get("role") in cfg.roles:
            return r["role"]
    guess = agent_id.rsplit("-", 1)[0]
    if guess in cfg.roles:
        return guess
    raise ValueError(f"rôle de {agent_id} inconnu : préciser --role")


def cmd_resume(a: argparse.Namespace) -> int:
    """Process the result a dead supervisor's agent wrote, as that supervisor would on restart."""
    project.require_human()
    root = _root(a.root)
    lay = Layout(root)
    cfg = config.load(lay.config)
    t = tasks.get(Blackboard(lay.state).read(), a.task_id)
    holder = t["claimed_by"]
    if t["status"] not in tasks.CLAIMED or not holder:
        raise project.ProjectError(f"{a.task_id} est {t['status']} : aucun résultat d'agent en attente")
    if presence.is_alive(lay.agents, holder):
        raise project.ProjectError(f"{holder} tourne : il traitera lui-même le résultat de {a.task_id}")
    if not ((lay.task_wt(a.task_id) / results.RESULT_FILE).exists() or lay.result_stash(a.task_id).exists()):
        raise project.ProjectError(f"aucun résultat écrit pour {a.task_id} : `factory release {a.task_id}` la rend")
    sup = Supervisor(root, a.role or _role_of(lay, cfg, holder), holder)
    print(f"Reprise en tant que {holder} (ses autres tâches éventuelles sont reprises ou rendues aussi)…", flush=True)
    try:
        sup.start()
    except Stopping:
        return 130
    finally:
        sup.close()
    t = tasks.get(Blackboard(lay.state).read(), a.task_id)
    print(f"{a.task_id} : {t['status']} (tentative {t['attempt']})")
    return 0


def cmd_note(a: argparse.Namespace) -> int:
    for line in project.note(_root(a.root), a.task_ids, a.message, a.all_pending, a.global_, a.restart):
        print(line)
    return 0


def cmd_unpause(a: argparse.Namespace) -> int:
    lifted = project.unpause(_root(a.root), a.providers)
    print(f"Pause levée : {', '.join(lifted)}" if lifted else "Aucun provider en pause.")
    return 0


def cmd_reconfigure(a: argparse.Namespace) -> int:
    for line in project.reconfigure(_root(a.root), Path(a.config), a.dry_run):
        print(line)
    return 0


def cmd_sync_base(a: argparse.Namespace) -> int:
    print(project.sync_base(_root(a.root), a.ref, run_checks=not a.no_checks, force=a.force))
    return 0


def cmd_clean(a: argparse.Namespace) -> int:
    for line in project.clean(_root(a.root), integration=a.integration, force=a.force,
                              discard_integration=a.discard_integration):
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
    s.add_argument("--graph", action="store_true", help="tâches restantes par niveau de dépendance, chemin critique")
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

    s = sub.add_parser("up", help="lancer les superviseurs du [pool] qui ne tournent pas déjà")
    s.add_argument("--roles", help="seulement ces rôles, avec leur nombre : `coder=2,reviewer=1` "
                                   "(sans nombre : celui du [pool])")
    s.add_argument("--skip-doctor", action="store_true", help="lancer malgré les erreurs bloquantes de `factory doctor`")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("log", help="journal des superviseurs (.factory/supervisors.log) : revues, merges, pauses")
    s.add_argument("-f", "--follow", action="store_true", help="suivre les nouvelles lignes")
    s.add_argument("--id", help="seulement ce superviseur (ex. coder-1, up)")
    s.add_argument("-n", "--lines", type=int, default=50, help="dernières lignes affichées (0 : tout ; défaut 50)")
    s.set_defaults(fn=cmd_log)

    s = sub.add_parser("stop", help="arrêter proprement des superviseurs (défaut : tous)")
    s.add_argument("--role", nargs="+", help="seulement ces rôles")
    s.add_argument("--id", nargs="+", help="seulement ces identifiants")
    s.add_argument("--after-task", action="store_true",
                   help="laisser finir la tâche en cours (sinon l'agent est coupé et la tâche rendue sans perdre d'essai)")
    s.add_argument("--wait", type=float, default=60, help="secondes d'attente de l'arrêt (défaut 60)")
    s.set_defaults(fn=cmd_stop)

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

    s = sub.add_parser("release", help="rendre une tâche sans compter sa tentative (cause extérieure à la tâche)")
    s.add_argument("task_id")
    s.add_argument("--to", choices=sorted(project.TARGETS),
                   help="pour une tâche BLOCKED : work (défaut, TODO), review (le travail soumis est relu à nouveau), "
                        "approved (toutes les revues avaient approuvé : le merge est retenté)")
    s.add_argument("--note", help="consigne pour l'agent suivant")
    s.add_argument("--fresh-worktree", action="store_true",
                   help="supprimer le worktree (branche gardée) : recréé avec post_worktree à la prochaine tentative "
                        "(automatique après un échec de post_worktree)")
    s.add_argument("--drop-result", action="store_true", help="jeter le résultat que l'agent a déjà écrit")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("resume", help="traiter le résultat écrit par l'agent d'un superviseur mort")
    s.add_argument("task_id")
    s.add_argument("--role", help="rôle du superviseur mort (défaut : son entrée du registre, ou son identifiant)")
    s.set_defaults(fn=cmd_resume)

    s = sub.add_parser("note", help="donner une consigne humaine à des tâches, ou à tout le run")
    s.add_argument("task_ids", nargs="*", metavar="TÂCHE")
    s.add_argument("-m", "--message", required=True, help="la consigne")
    s.add_argument("--all-pending", action="store_true", help="toutes les tâches ni approuvées ni mergées")
    s.add_argument("--global", dest="global_", action="store_true",
                   help="dans .factory/notes.md : chaque prompt la reçoit, tâches futures comprises")
    s.add_argument("--restart", action="store_true",
                   help="couper l'agent qui travaille sur ces tâches pour qu'il reparte avec la consigne "
                        "(tentative non comptée)")
    s.set_defaults(fn=cmd_note)

    s = sub.add_parser("unpause", help="lever la pause d'un provider avant sa reprise annoncée (défaut : toutes)")
    s.add_argument("providers", nargs="*")
    s.set_defaults(fn=cmd_unpause)

    s = sub.add_parser("clean", help="fin de run : supprimer worktrees et branches, archiver .factory/")
    s.add_argument("--integration", action="store_true",
                   help="supprimer aussi la branche d'intégration (seulement si mergée dans la branche courante)")
    s.add_argument("--force", action="store_true", help="nettoyer un run non terminé (le travail non mergé est perdu)")
    s.add_argument("--discard-integration", action="store_true",
                   help="avec --force : supprimer aussi la branche d'intégration non mergée (ref gardée sous "
                        "refs/factory-archive/)")
    s.set_defaults(fn=cmd_clean)

    s = sub.add_parser("reconfigure", help="remplacer la configuration figée du run (providers, modèles, pool…)")
    s.add_argument("--config", required=True, help="nouveau fichier de configuration")
    s.add_argument("--dry-run", action="store_true", help="montrer les changements sans les appliquer")
    s.set_defaults(fn=cmd_reconfigure)

    s = sub.add_parser("sync-base", help="merger la branche courante (ou une ref) dans l'intégration, vérifiée")
    s.add_argument("ref", nargs="?", help="défaut : la branche courante du dépôt")
    s.add_argument("--no-checks", action="store_true", help="sans relancer integration_checks")
    s.add_argument("--force", action="store_true",
                   help="accepter une branche qui commite node_modules/, .venv/… ou des fichiers ignorés")
    s.set_defaults(fn=cmd_sync_base)

    s = sub.add_parser("doctor", help="la machine et les outils conviennent-ils au run ? (mémoire, CLI, outils)")
    s.add_argument("--config", help="configuration à vérifier (défaut : celle du run, sinon l'intégrée)")
    s.add_argument("--probe", action="store_true", help="un court appel réel à chaque provider (démarrage, quota, crédits)")
    s.add_argument("-q", "--quiet", action="store_true", help="seulement les problèmes")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("validate", help="valider un fichier de configuration")
    s.add_argument("--config")
    s.set_defaults(fn=cmd_validate)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (config.ConfigError, envfile.EnvFileError, project.ProjectError, gitops.GitError, tasks.TransitionError,
            presence.AlreadyRunning, KeyError, ValueError) as e:
        print(f"erreur : {e}", file=sys.stderr)
        return 2
