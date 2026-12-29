from ..core.models import digest
from .base import Verdict
from .contract import validate


def author(review):
    d = review.delivery
    evidence = {
        "autor": review.task["employee_id"],
        "modelo": review.actual_model,
        "sha256": d["sha256"],
    }
    if digest(d["payload_json"]) != d["sha256"]:
        return Verdict(
            "REJECTED",
            "Hash incorrecto",
            evidence,
            [{"ruta": [], "regla": "sha256", "mensaje": "Regenerar el JSON"}],
            signed_by_employee_id=review.task["employee_id"],
        )
    return Verdict(
        "APPROVED",
        "Autor e integridad registrados",
        evidence,
        signed_by_employee_id=review.task["employee_id"],
    )


def qa(review):
    errors = validate(review.task, review.delivery, review.inputs)
    errors.extend(review.task.get("_artifact_errors", []))
    evidence = {
        "contrato": review.task["kind"],
        "validador": "JSON Schema 2020-12",
        "sha256": review.delivery["sha256"],
    }
    if errors:
        return Verdict(
            "REJECTED",
            "Incumple el contrato",
            evidence,
            errors,
        )
    return Verdict(
        "APPROVED",
        "Contrato válido",
        evidence,
    )
