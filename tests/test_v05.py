import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from company_agent.agents.ceo import pilot_plan
from company_agent.cli.main import main
from company_agent.config import Config
from company_agent.core.errors import PlanError
from company_agent.core.models import Plan, Task
from company_agent.core.planner import persist_plan
from company_agent.core.tick_engine import TickEngine
from company_agent.db.connection import connect, initialize
from company_agent.db.repositories import sign
from company_agent.gates.base import Verdict
from company_agent.llm.mock import MockProvider
from company_agent.llm.routing import Router


def test_v4_migration_preserves_v04_business_rows(db):
    persist_plan(db, pilot_plan())
    provider = MockProvider()
    engine = TickEngine(db, Config(allow_mock_ceo=True), Router({"mock-v1": (provider, 100), "mock-pro": (provider, 180)}))
    engine.tick()
    before = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
        "departments", "employees", "gate_policies", "tasks", "dependencies", "runs",
        "deliverables", "escalations", "signatures", "unblock_events", "budget",
        "planning_runs", "ledger")}
    db.execute("PRAGMA user_version=3")
    initialize(db)
    initialize(db)
    after = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in before}
    assert after == before
    assert db.execute("PRAGMA user_version").fetchone()[0] == 4
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_rejects_trivial_evidence_contract(db):
    plan = pilot_plan()
    trivial = replace(plan.tasks[0], schema={"type": "object", "properties": {"evidencia": {"type": "string", "minLength": 10}}})
    with pytest.raises(PlanError, match="Contrato trivial"):
        persist_plan(db, replace(plan, tasks=(trivial,)))


def test_study_profile_rejects_small_linear_plan(db):
    db.execute("UPDATE project_settings SET strict_kickoff=1,profile='estudio' WHERE id=1")
    with pytest.raises(PlanError, match="mínimo 20"):
        persist_plan(db, pilot_plan())


def test_signing_author_as_critic_is_rejected(db):
    persist_plan(db, pilot_plan())
    db.execute("INSERT INTO runs(task_id,employee_id,state,requested_model,config_json,started_at) VALUES('productos','editor','RUNNING','test','{}',1)")
    with pytest.raises(Exception, match="Separación de funciones"):
        sign(db, 1, None, "CRITIC_PASS", Verdict("APPROVED", "x", {}, signed_by_employee_id="editor"), 2)


def test_doctor_and_report_commands(db, tmp_path, capsys):
    path = tmp_path / "erp.db"
    initialize(db)
    assert main(["--db", str(path), "init"]) == 0
    assert main(["--db", str(path), "doctor"]) == 0
    output = capsys.readouterr().out
    assert "company-agent 0.5.0" in output and "Esquema erp.db: v4" in output
    assert "Paquete activo:" in output and "Ejecutable PATH:" in output
    report_json, report_md = tmp_path / "report.json", tmp_path / "report.md"
    assert main(["--db", str(path), "report", "--json", str(report_json), "--markdown", str(report_md)]) == 0
    data = json.loads(report_json.read_text(encoding="utf-8"))
    assert "quality_reviews" in data and "signatures_simuladas" in data and "version_comparison" in data and "planning_summary" in data
    assert "Informe auditable" in report_md.read_text(encoding="utf-8")

def test_study_kickoff_records_planning_and_board_gate(tmp_path, capsys):
    from company_agent.core.models import canonical

    db_path = tmp_path / "kickoff.db"
    main(["--db", str(db_path), "init"])
    props = {"type": "object", "required": ["artefactos", "resultados", "quality_scores", "issues"], "additionalProperties": False, "properties": {"artefactos": {"type": "array", "items": {"type": "string"}}, "resultados": {"type": "object"}, "issues": {"type": "array"}, "quality_scores": {"type": "object"}}}
    tasks = []
    for key in ["kickoff", "mvp", "pulido", "cierre"] + [f"t{i:02}" for i in range(16)]:
        kind = "hito" if key in {"kickoff", "mvp", "pulido", "cierre"} else "operativa"
        tasks.append({"id": key, "kind": kind, "description": f"Fase {key}", "instructions": "Implementar y comprobar", "schema": props, "employee": "worker", "priority": 0, "max_retries": 1})
    deps = [{"task": "mvp", "needs_task": "t00"}, {"task": "mvp", "needs_task": "t01"}, {"task": "pulido", "needs_task": "t02"}, {"task": "pulido", "needs_task": "t03"}, {"task": "cierre", "needs_task": "mvp"}, {"task": "cierre", "needs_task": "pulido"}]
    data = {"perfil": "estudio", "pliego": {"requisitos_usuario": ["Inventario local"], "requisitos_propuestos": ["UX accesible"], "no_alcance": ["Nube"], "criterios_aceptacion": ["Exportación verificable"], "riesgos": ["CSV dañado"]}, "plan": {"departments": [], "employees": [{"id": "ceo", "department": "dg", "rank": "CEO", "prompt": "Coordina", "tier": "high", "boss": None}, {"id": "worker", "department": "producto", "rank": "Diseño", "prompt": "Construye", "tier": "mid"}], "tasks": tasks, "dependencies": deps}}
    plan_file = tmp_path / "kickoff.json"
    plan_file.write_text(json.dumps(data), encoding="utf-8")
    assert main(["--db", str(db_path), "kickoff", "--archivo", str(plan_file), "--perfil", "estudio", "--stop-after-kickoff"]) == 0
    assert main(["--db", str(db_path), "siguiente"]) == 0
    assert "AWAITING_BOARD" in capsys.readouterr().out
    with closing(connect(db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM planning_runs").fetchone()[0] == 1
        assert db.execute("SELECT state FROM tasks WHERE id='kickoff'").fetchone()[0] == "AWAITING_BOARD"
    assert main(["--db", str(db_path), "aprobar-kickoff"]) == 0
    assert main(["--db", str(db_path), "siguiente"]) == 0
    assert '"run_id": 1' in capsys.readouterr().out

def test_real_artifact_hash_and_imported_origin(db, tmp_path, monkeypatch):
    import hashlib
    import os
    import time
    from company_agent.core.host import HostEngine
    from company_agent.core.models import Employee, Plan

    monkeypatch.chdir(tmp_path)
    contract = {"type": "object", "required": ["artefactos", "resultados", "quality_scores", "issues"], "additionalProperties": False, "properties": {"artefactos": {"type": "array", "items": {"type": "object", "required": ["ruta", "sha256"], "properties": {"ruta": {"type": "string"}, "sha256": {"type": "string"}}}}, "resultados": {"type": "object"}, "issues": {"type": "array"}, "quality_scores": {"type": "object"}}}
    file = tmp_path / "built.txt"
    file.write_text("real output", encoding="utf-8")
    os.utime(file, (time.time() - 60, time.time() - 60))
    plan = Plan(tasks=(Task("artefacto", "operativa", "Genera archivo", "Guardar y verificar", contract, "worker"),), employees=(Employee("ceo", "dg", "CEO", "Dirigir", None, "high"), Employee("worker", "producto", "Autor", "Producir", "ceo", "mid")))
    persist_plan(db, plan)
    claim = HostEngine(db).next_task()
    payload = {"artefactos": [{"ruta": "built.txt", "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}], "resultados": {"ok": True}}
    out = HostEngine(db).submit(claim["run_id"], {"informe_humano": "Archivo verificado", "payload_json": payload, "tipo_esquema": "operativa"})
    assert out["status"] == "REJECTED -> PENDING"
    row = db.execute("SELECT relative_path,size_bytes,sha256,origin FROM deliverable_artifacts").fetchone()
    assert tuple(row) == ("built.txt", len(b"real output"), hashlib.sha256(b"real output").hexdigest(), "IMPORTED")
    sig = db.execute("SELECT errores_json FROM signatures WHERE gate='QA_PASS'").fetchone()[0]
    assert "PREEXISTENTE" in sig

def test_critic_rounds_and_hard_cap_escalates(db, monkeypatch):
    from company_agent.gates.manager import critic
    from company_agent.gates.base import Review
    from company_agent.core.models import Employee, Plan
    from company_agent.llm.base import Result

    issues = [{"severidad": "baja", "ubicacion": f"módulo {i}", "correccion": "Ajustar"} for i in range(5)]
    policy = {"profile": "estudio", "min_polish_rounds": 2, "min_issues_found": 5, "min_score": 8, "max_polish_rounds": 4}
    task_snapshot = {"_run_config": {"quality_policy": policy, "review_round": 1}}
    payload = {"quality_scores": {axis: {"score": 8, "evidence": "medición y comprobación verificable"} for axis in ("tecnica", "funcionalidad", "profundidad", "ux_acabado", "fidelidad_datos")}, "issues": issues}
    delivery = {"payload_json": json.dumps(payload)}
    assert critic(Review(task_snapshot, delivery, "test")).verdict == "REJECTED"
    task_snapshot["_run_config"]["review_round"] = 2
    assert critic(Review(task_snapshot, delivery, "test")).verdict == "APPROVED"

    db.execute("UPDATE project_settings SET profile='estudio',min_polish_rounds=2,min_issues_found=5,min_score=8,max_polish_rounds=1 WHERE id=1")
    schema = {"type": "object", "required": ["artefactos", "resultados", "quality_scores", "issues"], "additionalProperties": False, "properties": {"artefactos": {"type": "array"}, "resultados": {"type": "object"}, "issues": {"type": "array"}, "quality_scores": {"type": "object"}}}
    plan = Plan(tasks=(Task("integrar", "integracion", "Integración", "Integrar servicio", schema, "worker", max_retries=0),), employees=(Employee("ceo", "dg", "CEO", "Dirigir", None, "high"), Employee("worker", "ingenieria", "Ingeniero", "Integrar", "ceo", "mid")))
    persist_plan(db, plan)
    provider = MockProvider()
    monkeypatch.setattr(provider, "generate", lambda request: Result("ok", {"artefactos": [], "resultados": {}, "issues": [], "quality_scores": {"tecnica": 8}}, "integracion", "mock-v1", 1, 1, 1))
    engine = TickEngine(db, Config(), Router({"mock-v1": (provider, 100), "mock-pro": (provider, 180)}))
    result = engine.tick()
    assert "AWAITING_BOARD" in result
    assert db.execute("SELECT state FROM escalations").fetchone()[0] == "OPEN"
    assert tuple(db.execute("SELECT round_number,verdict FROM quality_reviews").fetchone()) == (1, "REJECTED")



