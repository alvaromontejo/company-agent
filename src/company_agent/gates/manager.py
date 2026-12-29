import json

from ..core.errors import ToolError
from .base import Gate, Verdict
from .deterministic import author, qa


def ceo_ok(review):
    config = review.task.get("_run_config", {})
    if config.get("board_approved"):
        return Verdict("APPROVED", "Aprobación humana registrada por BOARD", {"revisor": "BOARD", "sha256": review.delivery["sha256"]})
    if not config.get("allow_mock_ceo", False):
        return Verdict("REJECTED", "CEO_OK espera una decisión humana; use --allow-mock-ceo para simulación", {"estado": "AWAITING_BOARD"})
    return Verdict(
        "APPROVED",
        "SIMULADO · CEO_OK mock autorizado explícitamente",
        {"revisor": config.get("independent_reviewer"), "simulado": True, "sha256": review.delivery["sha256"]},
        signed_by_employee_id=config.get("independent_reviewer"),
    )


GATES: dict[str, Gate] = {
    "AUTHOR": Gate(author, deterministic=True),
    "QA_PASS": Gate(qa, deterministic=True),
    "CEO_OK": Gate(ceo_ok, deterministic=False, required_employee="ceo"),
    "CRITIC_PASS": Gate(lambda review: critic(review), deterministic=False),
}


def critic(review):
    payload = json.loads(review.delivery["payload_json"])
    raw_scores = payload.get("quality_scores", {}) if isinstance(payload, dict) else {}
    axes = ("tecnica", "funcionalidad", "profundidad", "ux_acabado", "fidelidad_datos")
    scores = {}
    for axis in axes:
        value = raw_scores.get(axis, 8) if isinstance(raw_scores, dict) else 8
        score = value.get("score", 8) if isinstance(value, dict) else value
        evidence = value.get("evidence", "Revisión del entregable y sus criterios") if isinstance(value, dict) else "Revisión del entregable y sus criterios"
        scores[axis] = {"score": score, "evidence": evidence}
    issues = payload.get("issues", []) if isinstance(payload, dict) else []
    policy = review.task.get("_run_config", {}).get("quality_policy", {})
    round_number = review.task.get("_run_config", {}).get("review_round", 1)
    floor = policy.get("min_score", 8)
    values = [axis["score"] for axis in scores.values()]
    invalid = any(not isinstance(value, int) or value < 1 or value > 10 for value in values)
    strict_scores_missing = policy.get("profile") in {"estandar", "estudio"} and (
        not isinstance(raw_scores, dict)
        or any(axis not in raw_scores or not isinstance(raw_scores[axis], dict)
               or not isinstance(raw_scores[axis].get("evidence"), str)
               or len(raw_scores[axis].get("evidence", "").strip()) < 20 for axis in axes)
        or not isinstance(issues, list)
        or any(not isinstance(issue, dict)
               or issue.get("severidad") not in {"bloqueante", "alta", "media", "baja"}
               or not isinstance(issue.get("ubicacion"), str)
               or not isinstance(issue.get("correccion"), str) for issue in issues)
    )
    if strict_scores_missing:
        invalid = True
    too_few_issues = round_number == 1 and len(issues) < policy.get("min_issues_found", 0) and policy.get("profile") in {"estandar", "estudio"}
    too_few_rounds = round_number < policy.get("min_polish_rounds", 0)
    open_high = any(isinstance(i, dict) and i.get("severidad") in ("bloqueante", "alta") and not i.get("resuelto", False) for i in issues)
    verdict = "REJECTED" if invalid or min(values, default=0) < floor or open_high or too_few_issues or too_few_rounds else "APPROVED"
    errors = []
    if invalid or min(values, default=0) < floor:
        errors.append({"regla": "min_score", "esperado": floor, "scores": scores, "motivo": "Falta evidencia independiente de puntuación" if strict_scores_missing else "Puntuación fuera de umbral"})
    if open_high:
        errors.append({"regla": "issues_abiertos", "mensaje": "Cerrar issues bloqueantes/altos", "issues": issues})
    if too_few_issues:
        errors.append({"regla": "min_issues_found", "esperado": policy.get("min_issues_found"), "encontrados": len(issues)})
    if too_few_rounds:
        errors.append({"regla": "min_polish_rounds", "esperado": policy.get("min_polish_rounds"), "ronda": round_number})
    return Verdict(verdict, "Revisión crítica adversaria", {"scores": scores, "issues": issues}, errors, "critic-bot")


def ordered_gates(gates):
    if (
        not isinstance(gates, list)
        or not gates
        or any(not isinstance(g, str) or g not in GATES for g in gates)
        or len(set(gates)) != len(gates)
    ):
        raise ToolError("Política de auditoría inválida")
    return sorted(gates, key=lambda g: not GATES[g].deterministic)


def audit(review):
    gates = ordered_gates(json.loads(review.task["gates_json"]))
    results = {}
    stopped_by = None
    for name in gates:
        if stopped_by:
            result = Verdict("SKIPPED", "Auditoría detenida", {"puerta": stopped_by})
        else:
            try:
                result = GATES[name](review)
                if result.verdict not in ("APPROVED", "REJECTED"):
                    raise ToolError("Veredicto inválido")
            except Exception as exc:  # noqa: BLE001 - no persistir mensajes externos
                result = Verdict(
                    "ERROR",
                    "Fallo técnico de la puerta",
                    {"sha256": review.delivery["sha256"]},
                    [{"tipo": type(exc).__name__, "puerta": name}],
                )
            if result.verdict != "APPROVED":
                stopped_by = name
        results[name] = result
    return results
