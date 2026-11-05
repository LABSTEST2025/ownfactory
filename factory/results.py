"""Validation of the result files agents write. Invalid output never changes state."""

from __future__ import annotations

import json
from pathlib import Path

from factory.tasks import PlanError, validate_plan_items

RESULT_FILE = ".factory-result.json"


class ResultError(Exception):
    pass


def _nonempty(data: dict, key: str) -> str:
    v = data.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ResultError(f"champ {key!r} manquant ou vide")
    return v.strip()


def load(path: Path) -> dict:
    if not path.exists():
        raise ResultError(f"fichier résultat {path.name} absent")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ResultError(f"JSON invalide : {e}") from e
    if not isinstance(data, dict):
        raise ResultError("le résultat doit être un objet JSON")
    return data


def parse_doer(kind: str, data: dict) -> dict:
    status = data.get("status")
    if status not in ("done", "blocked"):
        raise ResultError("'status' doit valoir 'done' ou 'blocked'")
    out = {"status": status, "summary": _nonempty(data, "summary")}
    if status == "blocked":
        out["blocked_reason"] = _nonempty(data, "blocked_reason")
    elif kind == "plan":
        try:
            out["tasks"] = validate_plan_items(data.get("tasks"))
        except PlanError as e:
            raise ResultError(f"plan invalide : {e}") from e
    return out


def parse_review(data: dict) -> dict:
    verdict = data.get("verdict")
    if verdict not in ("approve", "reject"):
        raise ResultError("'verdict' doit valoir 'approve' ou 'reject'")
    findings = data.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        raise ResultError("'findings' doit être une liste d'objets")
    for i, f in enumerate(findings):
        if not isinstance(f.get("issue"), str) or not f["issue"].strip():
            raise ResultError(f"findings[{i}].issue manquant")
    blocking = [f for f in findings if f.get("severity", "major") != "minor"]
    if verdict == "reject" and not blocking:
        raise ResultError("un rejet exige au moins un finding non 'minor'")
    return {"verdict": verdict, "summary": _nonempty(data, "summary"), "findings": findings}


def format_findings(review: dict) -> str:
    lines = [review["summary"]]
    for f in review["findings"]:
        where = f.get("file", "")
        lines.append(f"- [{f.get('severity', 'major')}] {where} {f['issue'].strip()}"
                     + (f" -> attendu : {f['fix'].strip()}" if isinstance(f.get("fix"), str) and f["fix"].strip() else ""))
    return "\n".join(lines)
