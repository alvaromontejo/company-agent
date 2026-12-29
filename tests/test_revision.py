import json
from dataclasses import replace
from sqlite3 import IntegrityError

import pytest

from company_agent.agents.ceo import pilot_plan
from company_agent.cli.board import resolve
from company_agent.cli.main import main
from company_agent.cli.morning_report import report
from company_agent.config import Config
from company_agent.core.errors import CompanyError, PlanError
from company_agent.core.models import Plan, Task, canonical
from company_agent.core.planner import persist_plan
from company_agent.db.connection import initialize
from company_agent.gates import manager
from company_agent.gates.base import Gate, Verdict
from company_agent.gates.contract import validate


def reach_milestone(engine, db):
    for _ in range(4):
        engine.tick()
    resolve(db, 1, "corregir")
    assert "acceso · DONE" in engine.tick()


def test_relational_signers_and_historical_roles(engine, pilot, capsys):
    reach_milestone(engine, pilot)
    engine.tick()
    pilot.execute("UPDATE employees SET rank='Director',department_id='dg' WHERE id='editor'")
    pilot.execute("UPDATE departments SET name='Otro' WHERE id='catalogo'")
    rows = pilot.execute("""
        SELECT s.gate,e.id,s.signed_rank,d.id FROM signatures s
        LEFT JOIN employees e ON e.id=s.signed_by_employee_id
        LEFT JOIN departments d ON d.id=s.signed_department_id
    """)
    records = {tuple(r) for r in rows}
    assert ("AUTHOR", "editor", "Especialista", "catalogo") in records
    assert ("QA_PASS", "qa-bot", "Validador automático", "qa") in records
    assert ("CEO_OK", "editor", "Especialista", "catalogo") in records
    assert ("BOARD", None, "Consejo humano", None) in records
    with pytest.raises(IntegrityError):
        pilot.execute("UPDATE signatures SET signed_by_employee_id='missing' WHERE id=1")
    report(pilot)
    out = capsys.readouterr().out
    assert "editor | Catálogo interno | Especialista" in out
    assert "Catálogo interno | mock-v1" in out
    assert "CEO_OK | APPROVED | editor | Catálogo interno | Especialista" in out


def test_snapshot_survives_recovery_and_edits(engine, pilot, mock, now, monkeypatch):
    def interrupted(review):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setitem(manager.GATES, "QA_PASS", Gate(interrupted, True))
        with pytest.raises(KeyboardInterrupt):
            engine.tick()
    pilot.execute("UPDATE employees SET prompt='cambio',rank='Nuevo' WHERE id='editor'")
    pilot.execute(
        "UPDATE tasks SET schema_json='{}',gates_json='[\"AUTHOR\"]' WHERE id='productos'"
    )
    now[0] += Config().lease_seconds
    assert "REJECTED" in engine.tick()
    assert len(mock.calls) == 1
    config = json.loads(pilot.execute("SELECT config_json FROM runs").fetchone()[0])
    assert config["prompt"] == mock.calls[0].prompt != "cambio"
    assert config["schema_json"] == mock.calls[0].context["contrato"]
    assert config["instructions"] == mock.calls[0].context["instrucciones"]
    assert (
        pilot.execute("SELECT signed_rank FROM signatures WHERE gate='AUTHOR'").fetchone()[0]
        == "Especialista"
    )


def test_tier_and_override(engine, pilot, mock):
    reach_milestone(engine, pilot)
    assert "piloto · DONE" in engine.tick()
    assert [c.model for c in mock.calls] == ["mock-v1"] * 5 + ["mock-pro"]
    row = pilot.execute("""SELECT requested_model,actual_model,estimate_micro,cost_micro
                         FROM runs JOIN ledger ON runs.id=ledger.run_id WHERE runs.id=6""").fetchone()
    assert tuple(row) == ("mock-pro", "mock-pro", 180, 120)
    assert engine.router.resolve("high", "mock-v1")[0] == "mock-v1"
    with pytest.raises(CompanyError, match="tier"):
        engine.router.resolve("sin-ruta", "auto")


def test_missing_input_field_corrected_without_sending_inputs(engine, pilot, mock, monkeypatch):
    reach_milestone(engine, pilot)
    original = mock.generate

    def omit(request):
        result = original(request)
        del result.payload_json["productos"][0]["sku"]
        return result

    with monkeypatch.context() as patch:
        patch.setattr(mock, "generate", omit)
        assert "piloto · REJECTED" in engine.tick()
    assert "piloto · DONE" in engine.tick()
    ctx = mock.calls[-1].context
    assert set(ctx) == {
        "descripcion",
        "instrucciones",
        "contrato",
        "ultimo_rechazado",
        "errores_json",
    }
    assert "sku" not in ctx["ultimo_rechazado"]["payload_json"]["productos"][0]
    (error,) = ctx["errores_json"]
    assert error["ruta"] == ["productos", 0, "sku"] and error["valor_origen"] == "A"
    assert (
        error["sha256_origen"]
        == pilot.execute("SELECT sha256 FROM deliverables WHERE id=2").fetchone()[0]
    )
    assert ctx["errores_json"] == json.loads(
        pilot.execute(
            "SELECT errores_json FROM signatures WHERE run_id=6 AND gate='QA_PASS'"
        ).fetchone()[0]
    )
    assert (
        json.loads(
            pilot.execute("SELECT payload_json FROM deliverables WHERE run_id=7").fetchone()[0]
        )["productos"][0]["sku"]
        == "A"
    )


@pytest.mark.parametrize("values", [[], ["a", "b"], ["x" * 2049]])
def test_no_unsafe_hint(values):
    task = {"schema_json": canonical({"type": "object", "required": ["campo"]}), "kind": "t"}
    delivery = {"tipo_esquema": "t", "payload_json": "{}"}
    sources = [{"payload_json": {"campo": value}, "sha256": "abc"} for value in values]
    (error,) = validate(task, delivery, sources)
    assert "valor_origen" not in error


def test_policy_is_separate_and_frozen(engine, pilot, monkeypatch):
    order = []

    def record(name):
        def review(_):
            order.append(name)
            return Verdict("APPROVED", name, {})

        return review

    monkeypatch.setitem(manager.GATES, "SEC_PASS", Gate(record("SEC_PASS"), True))
    monkeypatch.setitem(manager.GATES, "LEGAL_PASS", Gate(record("LEGAL_PASS"), False))
    pilot.execute(
        "INSERT INTO gate_policies VALUES('revision',?)", (canonical(["LEGAL_PASS", "SEC_PASS"]),)
    )
    persist_plan(
        pilot, Plan((Task("nueva", "revision", "Prueba", "x", {}, "editor", priority=100),))
    )
    pilot.execute("UPDATE gate_policies SET gates_json='[\"AUTHOR\"]' WHERE kind='revision'")
    from company_agent.llm.base import Result

    monkeypatch.setattr(
        engine.router.providers["mock-v1"][0],
        "generate",
        lambda _: Result("ok", {}, "revision", "mock-v1", 1, 1, 1),
    )
    assert "nueva · DONE" in engine.tick()
    assert order == ["SEC_PASS", "LEGAL_PASS"]


def test_invalid_policy_rejected_before_plan(db):
    db.execute("UPDATE gate_policies SET gates_json='[\"MISSING\"]' WHERE kind='catalogo'")
    with pytest.raises(PlanError, match="Política"):
        persist_plan(db, pilot_plan())
    assert not db.execute("SELECT * FROM employees").fetchall()


def test_blocked_cli_and_audit_log(engine, pilot, tmp_path, capsys):
    args = ["--db", str(tmp_path / "test.sqlite3")]
    engine.tick()
    pilot.execute("UPDATE tasks SET retry_from_id=NULL WHERE id='productos'")
    assert "BLOCKED" in engine.tick()
    main([*args, "bloqueadas"])
    assert "productos" in capsys.readouterr().out
    main([*args, "desbloquear", "productos", "--motivo", "Verificar enlace"])
    assert pilot.execute("SELECT reason FROM unblock_events").fetchone()[0] == "Verificar enlace"
    assert "productos · DONE" in engine.tick()
    with pytest.raises(SystemExit):
        main([*args, "desbloquear", "productos", "--motivo", "otro"])
    main([*args, "ejecucion", "1"])
    assert "schema_json" in capsys.readouterr().out


def test_unblock_never_fabricates_signature(engine, pilot, tmp_path, mock):
    engine.tick()
    pilot.execute("DELETE FROM signatures WHERE verdict='REJECTED'")
    assert "BLOCKED" in engine.tick()
    with pytest.raises(SystemExit):
        main(
            [
                "--db",
                str(tmp_path / "test.sqlite3"),
                "desbloquear",
                "productos",
                "--motivo",
                "comprobar",
            ]
        )
    assert pilot.execute("SELECT state FROM tasks WHERE id='productos'").fetchone()[0] == "BLOCKED"
    assert len(mock.calls) == 1 and not pilot.execute("SELECT * FROM unblock_events").fetchall()


def test_upgrade_only_backfills_known_facts(engine, pilot):
    reach_milestone(engine, pilot)
    engine.tick()
    pilot.execute("DROP INDEX by_signer")
    for field in (
        "signed_by_employee_id",
        "signed_department_id",
        "signed_rank",
        "signed_department_name",
    ):
        pilot.execute(f"ALTER TABLE signatures DROP COLUMN {field}")
    pilot.execute("PRAGMA user_version=0")
    initialize(pilot)
    initialize(pilot)
    assert pilot.execute("SELECT COUNT(*) FROM signatures").fetchone()[0] == 15
    assert (
        pilot.execute(
            "SELECT signed_by_employee_id FROM signatures WHERE gate='CEO_OK'"
        ).fetchone()[0]
        == "editor"
    )
    assert pilot.execute("SELECT COUNT(signed_rank) FROM signatures").fetchone()[0] == 0
    assert not pilot.execute("PRAGMA foreign_key_check").fetchall()


def test_missing_boss(db):
    plan = pilot_plan()
    employee = replace(plan.employees[0], boss="desconocido")
    with pytest.raises(PlanError, match="desconocido"):
        persist_plan(db, replace(plan, employees=(employee,)))
