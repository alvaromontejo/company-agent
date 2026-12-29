"""Planificación facturable, separada de las ejecuciones de trabajo."""

import sqlite3
import time

from ..agents.ceo import PLANNING_PROMPT, planning_context
from ..db.connection import transaction
from ..llm.base import Request
from ..llm.routing import Router
from . import budget
from .errors import CompanyError, PlanError, TemporaryProviderError
from .models import canonical, digest
from .plan_contract import PLAN_SCHEMA, decode_plan
from .planner import persist_plan


def _reserve(db, config, model, estimate, brief, attempt, dry_run):
    now = int(time.time())
    with transaction(db):
        budget.recover_planning(db, now)
        remaining = budget.available(db, now)
        budget.check(estimate, remaining)
        key = db.execute(
            """INSERT INTO planning_runs
            (attempt,dry_run,brief_sha256,requested_model,state,started_at,lease_until)
            VALUES(?,?,?,?,'RUNNING',?,?)""",
            (attempt, dry_run, digest(brief), model, now, now + config.lease_seconds),
        ).lastrowid
        budget.reserve(db, key, estimate, remaining, planning=True)
    return key


def _generate(db, provider, request):
    try:
        result = provider.generate(request)
    except Exception as exc:  # noqa: BLE001 - aislar adaptadores externos
        temporary = isinstance(exc, TemporaryProviderError)
        with transaction(db):
            db.execute(
                "UPDATE ledger SET state=? WHERE planning_id=? AND state='RESERVED'",
                ("RELEASED" if temporary else "UNCERTAIN", request.run_id),
            )
            db.execute(
                """UPDATE planning_runs SET state='PROVIDER_ERROR',error_json=?,finished_at=?
                          WHERE id=?""",
                (canonical({"temporal": temporary}), int(time.time()), request.run_id),
            )
        if temporary:
            raise CompanyError(
                "Fallo temporal del proveedor al planificar. Reintenta más tarde."
            ) from None
        raise CompanyError(
            "El proveedor rechazó la petición o devolvió una respuesta inválida."
        ) from None
    with transaction(db):
        budget.settle(db, request.run_id, result, planning=True)
        db.execute(
            "UPDATE planning_runs SET state='RECEIVED',actual_model=? WHERE id=?",
            (result.actual_model, request.run_id),
        )
    return result


def plan_brief(db, brief, config, *, dry_run=False, router=None):
    config.require_local_provider()
    if not brief.strip():
        raise CompanyError("El encargo está vacío")
    if config.api_key and config.api_key in brief:
        raise CompanyError("Retira la credencial del encargo")
    router = router or Router.from_config(config)
    model, provider, estimate = router.resolve("high", "auto")
    context = planning_context(db, brief, config, PLAN_SCHEMA)
    if len(context["tasks"]) >= config.max_tasks:
        raise PlanError("No queda capacidad para tareas nuevas")
    for attempt in range(1, 4):
        key = _reserve(db, config, model, estimate, brief, attempt, dry_run)
        request = Request(key, model, PLANNING_PROMPT, "plan", context)
        result = _generate(db, provider, request)
        try:
            if result.tipo_esquema != "plan":
                raise PlanError("tipo_esquema debe ser plan")
            plan = decode_plan(db, result.payload_json)
            order = persist_plan(db, plan, config, planning_id=key, dry_run=dry_run)
            return plan, order
        except (PlanError, sqlite3.IntegrityError, RecursionError) as exc:
            diagnostic = (
                str(exc)
                if isinstance(exc, PlanError)
                else "Revisa las restricciones y la profundidad del plan"
            )
            with transaction(db):
                db.execute(
                    """UPDATE planning_runs SET state='REJECTED',finished_at=?,error_json=?
                              WHERE id=?""",
                    (int(time.time()), canonical({"error": diagnostic}), key),
                )
            if attempt == 3:
                raise PlanError(f"Plan rechazado tras tres intentos. {diagnostic}") from None
            context = {"ultimo_plan_rechazado": result.payload_json, "error": diagnostic}
