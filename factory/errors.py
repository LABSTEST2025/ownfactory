"""Incident log: one JSON file per error in .factory/errors/, so failures can be found and fixed.

Reviewer rejections are not errors (they are the normal loop) and are not recorded here;
they stay in each task's `feedback`.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

# kind -> (family, where to look for the fix)
KINDS: dict[str, tuple[str, str]] = {
    "checks_failed": ("projet", "le code produit ou les checks : lire la sortie, préciser la tâche via `unblock` si ça se répète"),
    "integration_failed": ("projet", "deux tâches incompatibles une fois mergées : la tâche est renvoyée avec la sortie ; si ça se répète, revoir le découpage du plan"),
    "final_checks_failed": ("projet", "les checks finaux échouent sur l'intégration complète : une tâche final-N est créée pour corriger"),
    "agent_blocked": ("projet", "la spec ou la tâche : répondre aux questions de l'agent via `factory unblock --note`"),
    "merge_conflict": ("projet", "le découpage du plan (tâches indépendantes sur les mêmes fichiers) : résoudre puis `unblock`"),
    "protected_path": ("agent", "l'agent a modifié la configuration des checks sans autorisation du plan : si c'était légitime, l'autoriser au plan (allow_protected)"),
    "environment_path": ("agent", "l'agent a commité des chemins d'environnement (node_modules, .venv, fichiers ignorés) : tâche renvoyée pour les retirer du suivi"),
    "suppression_added": ("agent", "l'agent a ajouté une suppression (noqa, ts-ignore, skip…) en mode reject : corriger le code, ou passer en mode review"),
    "timeout": ("agent", "tâche trop grosse ou agent bloqué : voir le log, découper ou augmenter timeout_minutes"),
    "invalid_result": ("agent", "l'agent n'a pas écrit un résultat valide : voir le log ; si ça se répète, revoir le contrat ou prompts.py"),
    "invalid_review": ("agent", "le reviewer n'a pas rendu de verdict exploitable : voir le log ; si ça se répète, revoir contrat/factory"),
    "environment": ("environnement", "git, post_worktree ou worktree manquant : corriger la machine ou la config"),
    "rate_limited": ("environnement", "quota ou limite de débit du fournisseur atteint : tâche rendue sans perdre d'essai, provider en pause pour tous ses superviseurs jusqu'à la réinitialisation annoncée (sinon rate_limit_pause_minutes) ; attendre, ou changer de provider"),
    "invalid_audit": ("agent", "l'audit de sécurité n'a pas produit de rapport valide (résultat, findings.json, validateurs) : voir le log et le rapport conservé dans .factory/audit/ ; `factory audit` pour relancer après un échec définitif"),
    "review_input_failed": ("environnement", "une commande d'entrée du reviewer ou de l'audit (ex. ocr) a échoué : la revue ou l'audit a continué sans elle ; vérifier l'outil, sa config et ses secrets (inputs_env_allow)"),
    "agent_start_failed": ("environnement", "la CLI de l'agent n'a pas démarré (machine saturée, serveur local absent) : tâche rendue sans compter d'essai, superviseur en pause (2, 4, 8… min) ; voir le log, la charge de la machine (`uptime`, `free -m`)"),
    "provider_unavailable": ("environnement", "la CLI de l'agent est introuvable : installer ou corriger [providers]"),
    "supervisor_crash": ("factory", "bug de la factory : voir la traceback"),
}


ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    """Terminal colour codes that CLIs print even into a log file."""
    return ANSI.sub("", text)


def record(errors_dir: Path, kind: str, *, task_id: str | None, attempt: int | None, agent_id: str,
           message: str, log: Path | None = None, traceback: str | None = None) -> Path:
    if kind not in KINDS:
        raise ValueError(f"type d'erreur inconnu : {kind}")
    family, fix = KINDS[kind]
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "kind": kind,
        "family": family,
        "task": task_id,
        "attempt": attempt,
        "agent": agent_id,
        "message": strip_ansi(message),
        "log": str(log) if log else None,
        "traceback": traceback,
        "where_to_fix": fix,
    }
    errors_dir.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%Y%m%dT%H%M%S')}-{time.time_ns() % 10**9:09d}-{task_id or 'none'}-{kind}.json"
    fd, tmp = tempfile.mkstemp(dir=errors_dir, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(entry, fh, indent=2, ensure_ascii=False)
    path = errors_dir / name
    os.replace(tmp, path)
    return path


def load_all(errors_dir: Path) -> list[dict]:
    """Every recorded incident, oldest first. Unreadable files are reported, not skipped silently."""
    out = []
    for p in sorted(errors_dir.glob("*.json")) if errors_dir.is_dir() else []:
        try:
            entry = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            entry = {"kind": "?", "family": "?", "task": None, "message": f"fichier illisible : {e}"}
        entry["file"] = str(p)
        out.append(entry)
    return out
