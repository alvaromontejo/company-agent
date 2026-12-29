import json
import hashlib
from pathlib import Path
import time
from uuid import uuid4

from ..agents.ceo import board_case
from ..config import DEFAULT_CONFIG
from ..db import repositories as repo
from ..db.connection import transaction
from ..gates.base import Review
from ..gates.manager import audit
from . import budget
from .errors import InconsistentData, TemporaryProviderError
from .models import canonical


class RunEngine:
    def __init__(self, db, config=DEFAULT_CONFIG, clock=time.time):
        self.db = db
        self.config = config
        self.clock = clock
        self.owner = uuid4().hex

    def now(self):
        return int(self.clock())

    def recover(self):
        """Si no hay respuesta durable se conserva la reserva como coste incierto."""
        now = self.now()
        with transaction(self.db):
            budget.recover_planning(self.db, now)
            rows = self.db.execute(
                """
                SELECT t.id,r.id AS run_id,t.failures,t.max_retries
                FROM tasks t JOIN runs r ON r.task_id=t.id
                WHERE t.state='RUNNING' AND t.lease_until<=? AND r.finished_at IS NULL
            """,
                (now,),
            ).fetchall()
            for task_id, run_id, failures, retries in rows:
                self.db.execute(
                    "UPDATE ledger SET state='UNCERTAIN' WHERE run_id=? AND state='RESERVED'",
                    (run_id,),
                )
                error = {"motivo": "lease expirado sin respuesta persistida"}
                repo.close_run(self.db, task_id, run_id, "INTERRUPTED", now, error)
                if failures >= retries:
                    self._escalate(task_id, run_id, error)
                else:
                    self.db.execute("UPDATE tasks SET failures=failures+1 WHERE id=?", (task_id,))
                    self._reschedule(task_id, 0)

    def _lease(self, task_id, now):
        self.db.execute(
            "UPDATE tasks SET lease_owner=?,lease_until=? WHERE id=?",
            (self.owner, now + self.config.lease_seconds, task_id),
        )

    def _resume_audit(self, now):
        pending = self.db.execute(
            """
            SELECT t.id,r.id FROM tasks t JOIN runs r ON r.task_id=t.id
            WHERE t.state='IN_AUDIT' AND t.lease_until<=? AND r.finished_at IS NULL
            ORDER BY r.id LIMIT 1
        """,
            (now,),
        ).fetchone()
        if pending:
            self._lease(pending[0], now)
        return pending

    def _start(self, task, model, provider, estimate, now):
        """Crear el intento y congelar su configuración dentro de la transacción de claim."""
        config = repo.snapshot(self.db, task)
        config.update(provider=provider, estimate_micro=estimate, lease_owner=self.owner)
        config["allow_mock_ceo"] = bool(getattr(self.config, "allow_mock_ceo", False))
        repo.transition(self.db, task["id"], "RUNNING")
        run_id = self.db.execute(
            """INSERT INTO runs
            (task_id,employee_id,state,requested_model,config_json,started_at)
            VALUES(?,?,'RUNNING',?,?,?)""",
            (task["id"], task["employee_id"], model, canonical(config), now),
        ).lastrowid
        mode = "host" if provider == "codex-host" else ("api" if self.config.provider == "openai" else "mock")
        self.db.execute("INSERT INTO execution_metrics(run_id,billing_mode,duration_s,estimated_tokens) VALUES(?,?,0,NULL)", (run_id, mode))
        self._lease(task["id"], now)
        return run_id, config

    def _reschedule(self, task_id, delay):
        repo.transition(self.db, task_id, "PENDING")
        self.db.execute(
            "UPDATE tasks SET next_attempt_at=? WHERE id=?", (self.now() + delay, task_id)
        )

    def _escalate(self, task_id, run_id, reason):
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        repo.open_case(self.db, task_id, run_id, board_case(task, reason), self.now())

    def _failure(self, task_id, run_id, state, exc):
        temporary = isinstance(exc, TemporaryProviderError)
        error = {"tipo": type(exc).__name__, "fase": state, "temporal": temporary}
        if state == "DATA_ERROR":
            error["motivo"] = str(exc)
        with transaction(self.db):
            task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            self.db.execute(
                "UPDATE ledger SET state=? WHERE run_id=? AND state='RESERVED'",
                ("RELEASED" if temporary or state == "DATA_ERROR" else "UNCERTAIN", run_id),
            )
            repo.close_run(self.db, task_id, run_id, state, self.now(), error)
            if state == "DATA_ERROR":
                repo.transition(self.db, task_id, "BLOCKED")
            elif temporary and task["failures"] < task["max_retries"]:
                self.db.execute("UPDATE tasks SET failures=failures+1 WHERE id=?", (task_id,))
                delay = max(1, self.config.backoff_seconds) * 2 ** min(task["failures"], 10)
                self._reschedule(task_id, delay)
            else:
                self._escalate(task_id, run_id, error)
        return self._status(task_id, run_id, state)

    def _audit(self, task_id, run_id):
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        delivery = self.db.execute(
            "SELECT * FROM deliverables WHERE run_id=?", (run_id,)
        ).fetchone()
        run = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        config = json.loads(run["config_json"])
        reviewer = self.db.execute("SELECT id FROM employees WHERE id<>? ORDER BY CASE WHEN rank LIKE '%CEO%' THEN 0 ELSE 1 END,id LIMIT 1", (run["employee_id"],)).fetchone()
        config["independent_reviewer"] = reviewer[0] if reviewer else None
        config["board_approved"] = bool(self.db.execute("SELECT 1 FROM escalations WHERE task_id=? AND state='RESOLVED' AND decision IS NOT NULL", (task_id,)).fetchone())
        settings = self.db.execute("SELECT profile,min_polish_rounds,min_issues_found,min_score,max_polish_rounds FROM project_settings WHERE id=1").fetchone()
        config["quality_policy"] = dict(settings) if settings else {"profile": "rapido", "min_polish_rounds": 0, "min_issues_found": 0, "min_score": 8, "max_polish_rounds": 4}
        config["review_round"] = self.db.execute("SELECT COUNT(*)+1 FROM quality_reviews q JOIN deliverables v ON v.id=q.deliverable_id WHERE v.task_id=?", (task_id,)).fetchone()[0]
        task = dict(
            task,
            employee_id=run["employee_id"],
            kind=config["kind"],
            gates_json=canonical(config["gates"]),
            _run_config=config,
        )
        if "schema_json" in config:
            task.update(
                schema_json=canonical(config["schema_json"]),
                description=config["description"],
                instructions=config["instructions"],
            )
        payload_data = json.loads(delivery["payload_json"]) if delivery else {}
        declared = payload_data.get("artefactos", payload_data.get("artifacts", [])) if isinstance(payload_data, dict) else []
        artifact_errors = []
        if declared:
            if not isinstance(declared, list):
                artifact_errors.append({"ruta": ["artefactos"], "regla": "array", "mensaje": "Declarar rutas como lista"})
            else:
                for item in declared:
                    relative = item.get("ruta") if isinstance(item, dict) else item
                    if not isinstance(relative, str) or not relative.strip():
                        artifact_errors.append({"ruta": ["artefactos"], "regla": "ruta", "mensaje": "Ruta relativa inválida"})
                        continue
                    path = Path(relative)
                    if path.is_absolute() or ".." in path.parts or not path.is_file():
                        artifact_errors.append({"ruta": ["artefactos", relative], "regla": "archivo", "mensaje": "Archivo declarado inexistente o ruta no relativa"})
                        continue
                    stat = path.stat()
                    content_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                    expected_hash = item.get("sha256") if isinstance(item, dict) else None
                    if expected_hash is not None and expected_hash != content_hash:
                        artifact_errors.append({"ruta": ["artefactos", relative], "regla": "sha256", "mensaje": "Hash declarado no coincide con disco"})
                    origin = "IMPORTED" if int(stat.st_mtime) < run["started_at"] else "PRODUCIDO"
                    self.db.execute("INSERT OR REPLACE INTO deliverable_artifacts(deliverable_id,relative_path,size_bytes,sha256,mtime,origin) VALUES(?,?,?,?,?,?)", (delivery["id"], path.as_posix(), stat.st_size, content_hash, int(stat.st_mtime), origin))
                    if origin == "IMPORTED" and not self.db.execute("SELECT audit_existing FROM tasks WHERE id=?", (task_id,)).fetchone()[0]:
                        artifact_errors.append({"ruta": ["artefactos", relative], "regla": "PREEXISTENTE", "mensaje": "Archivo anterior al inicio del run; marcado IMPORTED"})
        task["_artifact_errors"] = artifact_errors
        if not delivery or delivery["id"] != task["output_id"]:
            return self._failure(
                task_id, run_id, "DATA_ERROR", InconsistentData("Falta la entrega en auditoría")
            )
        try:
            inputs = tuple(repo.read_delivery(self.db, key) for key in config.get("input_ids", []))
            results = audit(Review(task, dict(delivery), run["actual_model"], inputs))
        except InconsistentData as exc:
            return self._failure(task_id, run_id, "DATA_ERROR", exc)
        except Exception as exc:  # noqa: BLE001 - aislar errores de puertas externas
            return self._failure(task_id, run_id, "TOOL_ERROR", exc)
        now = self.now()
        with transaction(self.db):
            error = None
            for name, result in results.items():
                if name == "CRITIC_PASS" and result.verdict in ("APPROVED", "REJECTED"):
                    reviewer = self.db.execute("SELECT id FROM employees WHERE id<>? ORDER BY CASE WHEN department_id='qa' THEN 0 ELSE 1 END,id LIMIT 1", (run["employee_id"],)).fetchone()
                    if reviewer:
                        result = type(result)(result.verdict, result.notes, result.evidence, result.errors, reviewer[0])
                    scores = result.evidence.get("scores", {"tecnica": 8})
                    issues = result.evidence.get("issues", [])
                    round_number = config.get("review_round", 1)
                    self.db.execute("INSERT INTO quality_reviews(run_id,deliverable_id,round_number,reviewer_employee_id,scores_json,issues_json,verdict,created_at) VALUES(?,?,?,?,?,?,?,?)", (run_id, delivery["id"], round_number, reviewer[0] if reviewer else None, canonical(scores), canonical(issues), result.verdict, now))
                repo.sign(self.db, run_id, delivery["id"], name, result, now)
                if result.verdict in ("REJECTED", "ERROR"):
                    error = {"puerta": name, "errores": result.errors}
            if error and results[error["puerta"]].verdict == "ERROR":
                repo.close_run(self.db, task_id, run_id, "TOOL_ERROR", now, error)
                self._escalate(task_id, run_id, error)
                return self._status(task_id, run_id, "TOOL_ERROR")
            awaiting_ceo = bool(error and error["puerta"] == "CEO_OK" and "espera una decisión humana" in results["CEO_OK"].notes)
            state = "AWAITING_BOARD" if awaiting_ceo else ("REJECTED" if error else "DONE")
            if awaiting_ceo:
                self._escalate(task_id, run_id, {"puerta": "CEO_OK", "motivo": "Aprobación humana del hito pendiente"})
            else:
                repo.transition(self.db, task_id, state)
            if error and not awaiting_ceo:
                self.db.execute(
                    """UPDATE tasks SET rejections=rejections+1,
                                   retry_from_id=output_id WHERE id=?""",
                    (task_id,),
                )
                critic_limit = error["puerta"] == "CRITIC_PASS" and config.get("review_round", 1) >= config.get("quality_policy", {}).get("max_polish_rounds", 4)
                if not critic_limit and (error["puerta"] == "CRITIC_PASS" or task["rejections"] < task["max_retries"]):
                    self._reschedule(task_id, self.config.backoff_seconds)
                else:
                    self._escalate(task_id, run_id, error)
            else:
                self.db.execute(
                    "UPDATE tasks SET completed_at=?,retry_from_id=NULL WHERE id=?", (now, task_id)
                )
            repo.close_run(self.db, task_id, run_id, "REJECTED" if awaiting_ceo else state, now, error)
            self.db.execute("UPDATE execution_metrics SET duration_s=? WHERE run_id=?", (max(0, now-run["started_at"]), run_id))
        return self._status(task_id, run_id, state)

    def _status(self, task_id, run_id, outcome):
        state = self.db.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        return f"#{run_id} {task_id} · {outcome} -> {state}"
