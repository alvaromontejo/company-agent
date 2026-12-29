"""Separar el claim de la entrega para que Codex trabaje fuera del proceso."""

import json
from datetime import UTC, datetime

from ..db import repositories as repo
from ..db.connection import transaction
from ..llm.base import Result
from .errors import CompanyError, InconsistentData
from .models import canonical
from .run_engine import RunEngine

HOST = "codex-host"


class HostEngine(RunEngine):
    def next_task(self):
        setting = self.db.execute("SELECT strict_kickoff,stop_after_kickoff,kickoff_approved,closed FROM project_settings WHERE id=1").fetchone()
        if setting and setting[3]:
            return {"status": "CLOSED", "reason": "El expediente está cerrado"}
        if setting and setting[0] and setting[1] and not setting[2]:
            return {"status": "AWAITING_BOARD", "reason": "Aprobación explícita del Kick-Off requerida; use aprobar-kickoff"}
        self.recover()
        while True:
            with transaction(self.db):
                now = self.now()
                pending = self._resume_audit(now)
                if not pending:
                    task = self.db.execute(repo.READY, (now, now)).fetchone()
                    if not task:
                        return self._idle()
                    repo.protect_host_history(self.db)
                    run_id, snapshot = self._start(task, HOST, HOST, 0, now)
                    # El importe cero es definitivo incluso si el host se interrumpe.
                    self.db.execute(
                        """INSERT INTO ledger(run_id,day,state,estimate_micro,cost_micro)
                        VALUES(?,?,'SETTLED',0,0)""",
                        (run_id, datetime.fromtimestamp(now, UTC).date().isoformat()),
                    )
                    break
            # Reanudar una auditoría interrumpida nunca necesita otra generación.
            self._audit(*pending)

        try:
            context = repo.context(self.db, task, snapshot)
        except InconsistentData as exc:
            self._failure(task["id"], run_id, "DATA_ERROR", exc)
            raise
        return {
            "run_id": run_id,
            "task_id": task["id"],
            "employee_id": task["employee_id"],
            "rank": snapshot["rank"],
            "department": snapshot["department_name"],
            "kind": snapshot["kind"],
            "prompt": snapshot["prompt"],
            "contexto": context,
        }

    def _idle(self):
        cases = self.db.execute("SELECT COUNT(*) FROM escalations WHERE state='OPEN'").fetchone()[0]
        return {
            "status": "IDLE",
            "escalaciones_abiertas": cases,
            "en_curso": [
                dict(r)
                for r in self.db.execute("""
                    SELECT r.id AS run_id,t.id AS task_id,t.lease_until
                    FROM runs r JOIN tasks t ON t.id=r.task_id WHERE r.finished_at IS NULL
                    ORDER BY r.id""")
            ],
        }

    def submit(self, run_id, response):
        if not isinstance(response, dict) or set(response) != {
            "informe_humano",
            "payload_json",
            "tipo_esquema",
        }:
            raise CompanyError(
                "La respuesta requiere exactamente informe_humano, payload_json y tipo_esquema"
            )
        for field in ("informe_humano", "tipo_esquema"):
            if not isinstance(response[field], str) or not response[field].strip():
                raise CompanyError(f"{field} debe ser texto no vacío")
        result = Result(**response, actual_model=HOST, tokens_in=0, tokens_out=0, cost_micro=0)
        payload = canonical(result.payload_json)
        with transaction(self.db):
            now = self.now()
            row = self.db.execute(
                """
                SELECT t.id,t.lease_until,t.lease_owner,r.config_json
                FROM runs r JOIN tasks t ON t.id=r.task_id JOIN ledger l ON l.run_id=r.id
                WHERE r.id=? AND r.requested_model=? AND r.finished_at IS NULL
                AND r.state='RUNNING' AND t.state='RUNNING' AND t.employee_id=r.employee_id
                AND l.state='SETTLED' AND l.cost_micro=0 AND l.estimate_micro=0
            """,
                (run_id, HOST),
            ).fetchone()
            if not row:
                raise CompanyError("Ejecución inexistente, cerrada o ajena a codex-host")
            config = json.loads(row["config_json"])
            if (
                config.get("provider") != HOST
                or not row["lease_owner"]
                or row["lease_owner"] != config.get("lease_owner")
            ):
                raise CompanyError("El lease ya no pertenece a esta ejecución")
            if row["lease_until"] <= now:
                raise CompanyError("Lease expirado. Ejecuta siguiente para recuperar la tarea")
            task_id = row["id"]
            repo.save_delivery(self.db, task_id, run_id, result, payload, now)
        self._audit(task_id, run_id)
        state, error = self.db.execute(
            """SELECT t.state,r.error_json FROM runs r
            JOIN tasks t ON t.id=r.task_id WHERE r.id=?""",
            (run_id,),
        ).fetchone()
        outcome = {
            "run_id": run_id,
            "task_id": task_id,
            "status": "REJECTED -> PENDING" if state == "PENDING" else state,
        }
        if error:
            info = json.loads(error)
            outcome["errores_json"] = info.get("errores", [info])
            if "puerta" in info:
                outcome["puerta"] = info["puerta"]
        if state == "AWAITING_BOARD":
            outcome["escalacion_id"] = self.db.execute(
                "SELECT id FROM escalations WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        return outcome
