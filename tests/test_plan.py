from dataclasses import replace
from sqlite3 import IntegrityError

import pytest

from company_agent.agents.ceo import pilot_plan
from company_agent.config import Config
from company_agent.core.errors import CompanyError, PlanError
from company_agent.core.models import Dependency, Plan, Task
from company_agent.core.planner import persist_plan
from company_agent.core.state_machine import validate_transition
from company_agent.db.connection import initialize
from company_agent.db.repositories import READY


def test_seed(db):
    initialize(db)
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert tuple(db.execute("SELECT COUNT(*),SUM(active) FROM departments").fetchone()) == (7, 0)
    with pytest.raises(IntegrityError):
        db.execute("INSERT INTO departments(id,name,parent_id) VALUES('a','x','missing')")


@pytest.mark.parametrize(
    "source,target",
    [
        ("PENDING", "DONE"),
        ("DONE", "PENDING"),
        ("RUNNING", "DONE"),
        ("AWAITING_BOARD", "RUNNING"),
        ("BAD", "PENDING"),
    ],
)
def test_invalid_transitions(source, target):
    with pytest.raises(CompanyError):
        validate_transition(source, target)


@pytest.mark.parametrize(
    "edges",
    [
        (Dependency("acceso", "productos"), Dependency("productos", "acceso")),
        (Dependency("acceso", "acceso"),),
        (Dependency("acceso", "fantasma"),),
        (Dependency("fantasma", "acceso"),),
        (Dependency("productos", needs_output=100),),
        (Dependency("productos"),),
    ],
)
def test_invalid_batch_never_inserts(db, edges):
    statements = []
    db.set_trace_callback(statements.append)
    with pytest.raises(PlanError):
        persist_plan(db, replace(pilot_plan(), dependencies=edges))
    assert not any(sql.strip().upper().startswith("INSERT") for sql in statements)
    assert statements[0] == "BEGIN IMMEDIATE"
    assert statements[-1] == "ROLLBACK"
    assert not db.in_transaction


def test_cycle_including_existing_edges(pilot):
    extra = Task("extra", "acceso", "x", "y", {}, "editor")
    with pytest.raises(PlanError, match="Ciclo"):
        persist_plan(
            pilot, Plan((extra,), (Dependency("productos", "extra"), Dependency("extra", "piloto")))
        )
    assert pilot.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 3


@pytest.mark.parametrize("config", [Config(max_depth=1), Config(max_tasks=2)])
def test_limits(db, config):
    with pytest.raises(PlanError):
        persist_plan(db, pilot_plan(), config)
    assert db.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 0


def test_atomic_rollback_on_bad_employee(db):
    plan = pilot_plan()
    with pytest.raises(PlanError, match="missing"):
        persist_plan(
            db, replace(plan, tasks=(replace(plan.tasks[0], employee="missing"),), dependencies=())
        )
    assert db.execute("SELECT COUNT(*) FROM departments").fetchone()[0] == 7


def test_multiple_dependencies_and_versions(engine, pilot, now, mock):
    engine.tick()
    engine.tick()

    # La v1 está rechazada. La v2 está aprobada.
    def task(key, priority):
        return Task(key, "catalogo", "Otra tarea", "x", {}, "editor", priority=priority)

    persist_plan(
        pilot,
        Plan(
            (task("bad", 200), task("good", 100), replace(task("input", 90), input_id=1)),
            (
                Dependency("good", "productos"),
                Dependency("good", needs_output=2),
                Dependency("bad", needs_output=1),
            ),
        ),
    )
    assert "good" in engine.tick()
    assert len(mock.calls[-1].context["inputs"]) == 1
    assert (
        mock.calls[-1].context["inputs"][0]["payload_json"]["productos"][0]["precio_centimos"]
        == 125
    )
    assert pilot.execute(READY, now * 2).fetchone()["id"] == "acceso"
    engine.tick()
    engine.tick()
    assert engine.tick() == "IDLE"
    assert pilot.execute("SELECT state FROM tasks WHERE id='piloto'").fetchone()[0] == "PENDING"
