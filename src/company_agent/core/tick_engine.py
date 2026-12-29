import time

from ..agents.worker import Worker
from ..config import DEFAULT_CONFIG
from ..db import repositories as repo
from ..db.connection import transaction
from ..llm.routing import Router
from . import budget
from .errors import BudgetExhausted, InconsistentData, ToolError
from .models import canonical
from .run_engine import RunEngine


class TickEngine(RunEngine):
    def __init__(self, db, config=DEFAULT_CONFIG, router=None, clock=time.time):
        super().__init__(db, config, clock)
        config.require_local_provider()
        self.router = router or Router.from_config(config)

    def _claim(self):
        now = self.now()
        with transaction(self.db):
            pending = self._resume_audit(now)
            if pending:
                return pending[0], pending[1], None, None
            remaining = budget.available(self.db, now)
            exhausted = None
            for task in self.db.execute(repo.READY, (now, now)):
                model, provider, estimate = self.router.resolve(task["tier"], task["model"])
                try:
                    budget.check(estimate, remaining)
                except BudgetExhausted as exc:
                    exhausted = exc
                    continue
                run_id, config = self._start(task, model, self.config.provider, estimate, now)
                budget.reserve(self.db, run_id, estimate, remaining)
                return task["id"], run_id, dict(task, model=model, snapshot=config), provider
            if exhausted:
                raise exhausted
            return None

    def tick(self):
        setting = self.db.execute("SELECT strict_kickoff,stop_after_kickoff,kickoff_approved,closed FROM project_settings WHERE id=1").fetchone()
        if setting and setting[3]:
            return "CLOSED · expediente ya cerrado"
        if setting and setting[0] and setting[1] and not setting[2]:
            return "AWAITING_BOARD · aprobación explícita del Kick-Off requerida"
        self.recover()
        try:
            claim = self._claim()
        except BudgetExhausted as exc:
            return f"BUDGET · {exc}"
        if claim is None:
            return "IDLE"
        task_id, run_id, task, provider = claim
        if task is not None:
            try:
                context = repo.context(self.db, task, task["snapshot"])
            except InconsistentData as exc:
                return self._failure(task_id, run_id, "DATA_ERROR", exc)
            try:
                worker = Worker(run_id, task["model"], task["prompt"], task["kind"], provider)
                result = worker.execute(context)
                payload = canonical(result.payload_json)
            except ToolError as exc:
                return self._failure(task_id, run_id, "TOOL_ERROR", exc)
            except Exception as exc:  # noqa: BLE001 - aislar errores de adaptadores externos
                return self._failure(task_id, run_id, "PROVIDER_ERROR", exc)
            with transaction(self.db):
                repo.save_delivery(self.db, task_id, run_id, result, payload, self.now())
                budget.settle(self.db, run_id, result)
        return self._audit(task_id, run_id)
