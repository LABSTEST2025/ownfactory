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


def parse_audit(data: dict) -> dict:
    status = data.get("status")
    if status not in ("complete", "incomplete"):
        raise ResultError("'status' doit valoir 'complete' ou 'incomplete'")
    out = {"complete": status == "complete", "summary": _nonempty(data, "summary")}
    if status == "incomplete":
        out["summary"] += f" (incomplet : {_nonempty(data, 'incomplete_reason')})"
    return out


def _where(rec: dict) -> str:
    for key in ("trace", "evidence"):
        for item in rec.get(key) or []:
            if isinstance(item, dict) and item.get("file"):
                return f"{item['file']}:{item['line']}" if item.get("line") else str(item["file"])
    return ""


def audit_findings(path: Path) -> list[dict]:
    """The audit's `findings.json` (security-audit skill schema) as factory findings: confirmed records with
    their overall severity, needs_validation ones as such. Rejected candidates are left out."""
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ResultError(f"{path.name} illisible : {e}") from e
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ResultError(f"{path.name} doit être une liste d'objets")
    out = []
    for r in records:
        verdict = r.get("verdict")
        if verdict == "confirmed":
            severity = ((r.get("severity") or {}).get("overall_severity")) or "?"
            fix = (r.get("remediation") or {}).get("strategy") or ""
        elif verdict == "needs_validation":
            severity = "à valider"
            plan = r.get("validation_plan") or {}
            fix = "; ".join(f"{k}: {v}" for k, v in plan.items()) if isinstance(plan, dict) else str(plan)
        else:
            continue
        title = str(r.get("title") or "").strip()
        desc = str(r.get("description") or "").strip()
        issue = f"{title} — {desc}" if desc else title
        out.append({"fingerprint": str(r.get("fingerprint") or ""), "verdict": verdict, "severity": severity,
                    "file": _where(r), "issue": issue[:1500], "fix": str(fix)[:1500]})
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "informational": 4, "à valider": 5}
    return sorted(out, key=lambda f: order.get(f["severity"], 6))
