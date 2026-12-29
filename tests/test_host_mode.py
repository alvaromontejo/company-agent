"""Operación de Codex sin proveedor, sockets ni credenciales."""

import json
import socket
import sqlite3
import urllib.request
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from company_agent.cli.main import main
from company_agent.core.host import HostEngine
from company_agent.db.connection import connect
from company_agent.llm.routing import Router


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("No debe usarse ninguna red ni proveedor en modo Codex")

    monkeypatch.chdir(tmp_path)
    for name in ("DB", "API_KEY", "LEASE_SECONDS", "BACKOFF_SECONDS", "MAX_TASKS", "MAX_DEPTH"):
        monkeypatch.delenv("COMPANY_" + name, raising=False)
    monkeypatch.setenv("COMPANY_PROVIDER", "openai")
    monkeypatch.setenv("COMPANY_API_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("COMPANY_HTTP_TIMEOUT", "no debe leerse")
    monkeypatch.setenv("COMPANY_PRICING_JSON", "no debe leerse")
    monkeypatch.setenv("COMPANY_GLOBAL_MICRO", "0")
    monkeypatch.setenv("COMPANY_DAILY_MICRO", "0")
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", forbidden)
    monkeypatch.setattr(Router, "from_config", forbidden)


@pytest.fixture
def cli(capsys):
    def call(*args, fail=False):
        if fail:
            with pytest.raises(SystemExit) as exc:
                main(list(args))
            assert exc.value.code == 2
            captured = capsys.readouterr()
            assert captured.out == ""
            return captured.err
        assert main(list(args)) == 0
        captured = capsys.readouterr()
        assert not captured.err
        if args[0] in {"siguiente", "entregar", "contexto-planificacion", "importar-plan"}:
            return json.loads(captured.out)
        return captured.out

    call("init")
    return call


DB = Path(".company-agent/erp.db")
IMPORT = ("importar-plan", "--archivo", "plan.json")


@pytest.fixture
def plan():
    schema = {
        "type": "object",
        "properties": {"cantidad": {"type": "integer", "minimum": 1}},
        "required": ["cantidad"],
        "additionalProperties": False,
    }
    return {
        "departments": [{"id": "inventario", "name": "Inventario físico", "parent": "dg"}],
        "employees": [
            {
                "id": "ceo",
                "rank": "CEO",
                "department": "dg",
                "boss": None,
                "tier": "high",
                "prompt": "Integra los resultados.",
            },
            {
                "id": "autor",
                "rank": "Técnico",
                "department": "inventario",
                "tier": "basic",
                "prompt": "Cuenta los elementos.",
            },
        ],
        "tasks": [
            {
                "id": "final",
                "kind": "hito",
                "employee": "ceo",
                "priority": 100,
                "description": "Verificar el recuento",
                "instructions": "Resumir el inventario.",
                "schema": schema,
            },
            {
                "id": "contar",
                "kind": "operativa",
                "employee": "autor",
                "parent": "final",
                "description": "Contar",
                "instructions": "Entregar un entero positivo.",
                "schema": schema,
                "max_retries": 1,
            },
        ],
        "dependencies": [{"task": "final", "needs_task": "contar"}],
    }


def save(plan):
    Path("plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8-sig")


def submit(cli, run_id, quantity, kind="operativa", fail=False):
    data = {
        "informe_humano": "Recuento físico.",
        "payload_json": {"cantidad": quantity},
        "tipo_esquema": kind,
    }
    Path("respuesta.json").write_text(json.dumps(data), encoding="utf-8")
    return cli("entregar", "--run-id", str(run_id), "--archivo", "respuesta.json", fail=fail)


def test_codex_full_flow(cli, plan):
    ctx = cli("contexto-planificacion")
    assert len(ctx["departments"]) == 7 and ctx["employees"] == []
    assert ctx["gate_policies"]["hito"] == ["AUTHOR", "QA_PASS", "CRITIC_PASS", "CEO_OK"]
    assert ctx["max_tasks"] == 50 and ctx["max_depth"] == 5
    assert ctx["plan_schema"]["additionalProperties"] is False
    save(plan)
    before = DB.read_bytes()
    preview = cli(*IMPORT, "--dry-run")
    assert preview["orden_topologico"] == ["contar", "final"] and preview["status"] == "VALIDATED"
    assert DB.read_bytes() == before
    assert cli(*IMPORT)["status"] == "COMMITTED"
    claim = cli("siguiente")
    assert claim["employee_id"] == "autor" and claim["task_id"] == "contar"
    assert claim["rank"] == "Técnico" and claim["department"] == "Inventario físico"
    assert claim["prompt"] == "Cuenta los elementos."
    assert claim["contexto"]["inputs"] == []
    with closing(connect(DB)) as db:
        run = db.execute("SELECT * FROM runs").fetchone()
        assert run["state"] == "RUNNING" and run["requested_model"] == "codex-host"
        snapshot = json.loads(run["config_json"])
        assert snapshot["prompt"] == claim["prompt"]
        assert snapshot["schema_json"] == claim["contexto"]["contrato"]
        assert snapshot["instructions"] == claim["contexto"]["instrucciones"]
        assert db.execute("SELECT cost_micro FROM ledger").fetchone()[0] == 0
        assert db.execute("SELECT billing_mode FROM execution_metrics").fetchone()[0] == "host"
        assert db.execute("SELECT lease_owner FROM tasks WHERE id='contar'").fetchone()[0]
        assert not db.execute("SELECT * FROM planning_runs").fetchall()
    assert cli("siguiente")["status"] == "IDLE"
    rejection = submit(cli, claim["run_id"], "3")
    assert rejection["status"] == "REJECTED -> PENDING" and rejection["puerta"] == "QA_PASS"
    retry = cli("siguiente")
    assert retry["run_id"] != claim["run_id"]
    context = retry["contexto"]
    assert set(context) == {
        "descripcion",
        "instrucciones",
        "contrato",
        "ultimo_rechazado",
        "errores_json",
    }
    assert context["errores_json"] == rejection["errores_json"]
    assert context["ultimo_rechazado"]["payload_json"] == {"cantidad": "3"}
    assert submit(cli, retry["run_id"], 3)["status"] == "DONE"
    final = cli("siguiente")
    assert final["task_id"] == "final"
    assert final["contexto"]["inputs"][0]["payload_json"] == {"cantidad": 3}
    gate = submit(cli, final["run_id"], 3, "hito")
    assert gate["status"] == "AWAITING_BOARD" and gate["puerta"] == "CEO_OK"
    cli("resolver", str(gate["escalacion_id"]), "corregir")
    final_retry = cli("siguiente")
    assert final_retry["task_id"] == "final"
    assert submit(cli, final_retry["run_id"], 3, "hito")["status"] == "DONE"
    assert cli("siguiente")["escalaciones_abiertas"] == 0
    report = cli("informe")
    assert "autor | Inventario físico | Técnico" in report
    assert "cerradas (2)" in report and "QA_PASS · 1" in report
    assert "CEO_OK | REJECTED" in report or "CEO_OK | APPROVED" in report
    with closing(connect(DB)) as db:
        assert tuple(
            db.execute(
                "SELECT COUNT(*),SUM(cost_micro),SUM(estimate_micro) FROM ledger WHERE state='SETTLED'"
            ).fetchone()
        ) == (4, 0, 0)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM runs WHERE actual_model='codex-host' AND finished_at IS NOT NULL"
            ).fetchone()[0]
            == 4
        )
        assert [
            r[0]
            for r in db.execute(
                "SELECT version FROM deliverables WHERE task_id='contar' ORDER BY id"
            )
        ] == [1, 2]
        for data, digest in db.execute("SELECT payload_json,sha256 FROM deliverables"):
            assert sha256(data.encode()).hexdigest() == digest
        assert not db.execute("SELECT * FROM tasks WHERE lease_owner IS NOT NULL").fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("cycle", "Ciclo"),
        ("extra", "additionalProperties"),
        ("parent", "padre inexistente"),
        ("contract", "Contrato inválido"),
        ("ref", "autocontenido"),
        ("depth", "Profundidad"),
    ],
)
def test_bad_plan_is_read_only(cli, plan, damage, message, monkeypatch):
    if damage == "cycle":
        plan["dependencies"].append({"task": "contar", "needs_task": "final"})
    elif damage == "extra":
        plan["tasks"][0]["shell"] = "unused"
    elif damage == "parent":
        plan["tasks"][1]["parent"] = "unknown"
    elif damage == "contract":
        plan["tasks"][0]["schema"] = {"type": "wrong"}
    elif damage == "ref":
        plan["tasks"][0]["schema"] = {"$ref": "https://example.invalid/contract"}
    else:
        monkeypatch.setenv("COMPANY_MAX_DEPTH", "1")
    save(plan)
    before = DB.read_bytes()
    assert message in cli(*IMPORT, fail=True)
    assert DB.read_bytes() == before


def test_free_even_when_over_limit_and_historical_signer(cli, plan):
    save(plan)
    cli(*IMPORT)
    with closing(connect(DB)) as db:
        db.execute(
            """INSERT INTO planning_runs(attempt,dry_run,brief_sha256,requested_model,state,started_at,lease_until)
                    VALUES(1,1,?,'old','VALIDATED',0,1)""",
            ("a" * 64,),
        )
        db.execute("""INSERT INTO ledger(planning_id,day,state,estimate_micro,cost_micro)
                      VALUES(1,'2026-01-01','SETTLED',25,25)""")
    run_id = cli("siguiente")["run_id"]
    with closing(connect(DB)) as db:
        db.execute(
            "UPDATE employees SET prompt='otro',rank='Jefe',department_id='dg' WHERE id='autor'"
        )
        db.execute("UPDATE tasks SET schema_json='{}' WHERE id='contar'")
        with pytest.raises(sqlite3.IntegrityError, match="inmutable"):
            db.execute("UPDATE runs SET config_json='{}'")
    assert submit(cli, run_id, 0)["status"] == "REJECTED -> PENDING"
    assert "autor | Inventario físico | Técnico" in cli("informe")
    with closing(connect(DB)) as db:
        for sql in [
            "UPDATE deliverables SET payload_json='{}'",
            "DELETE FROM signatures",
            "UPDATE ledger SET cost_micro=15 WHERE run_id=1",
            "DELETE FROM runs",
            "UPDATE runs SET state='DONE'",
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)


def test_board_idle_and_resume(cli, plan):
    plan["tasks"][1]["max_retries"] = 0
    save(plan)
    cli(*IMPORT)
    claim = cli("siguiente")
    out = submit(cli, claim["run_id"], -1)
    assert out["status"] == "AWAITING_BOARD"
    idle = cli("siguiente")
    assert idle["status"] == "IDLE" and idle["escalaciones_abiertas"] == 1
    assert "cantidad" in cli("consejo")
    cli("resolver", str(out["escalacion_id"]), "corregir")
    with closing(connect(DB)) as db, pytest.raises(sqlite3.IntegrityError, match="inmutable"):
        db.execute("UPDATE escalations SET decision='revisar'")
    retry = cli("siguiente")
    assert "Decisión del Consejo" in retry["contexto"]["instrucciones"]
    assert submit(cli, retry["run_id"], 3)["status"] == "DONE"


def test_invalid_or_repeated_submission(cli, plan):
    save(plan)
    cli(*IMPORT)
    run_id = cli("siguiente")["run_id"]
    for raw in ("{", '{"x":1,"x":2}', '{"tipo_esquema":"operativa"}', '{"payload_json":NaN}'):
        Path("respuesta.json").write_text(raw, encoding="utf-8")
        cli("entregar", "--run-id", str(run_id), "--archivo", "respuesta.json", fail=True)
    assert submit(cli, run_id, 1)["status"] == "DONE"
    assert "cerrada" in submit(cli, run_id, 1, fail=True)
    with closing(connect(DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM deliverables").fetchone()[0] == 1


def test_expiry_and_stale_submission(cli, plan):
    save(plan)
    cli(*IMPORT)
    expired = cli("siguiente")["run_id"]
    with closing(connect(DB)) as db:
        db.execute("UPDATE tasks SET lease_until=0 WHERE id='contar'")
    assert "expirado" in submit(cli, expired, 4, fail=True)
    current = cli("siguiente")["run_id"]
    assert expired != current
    submit(cli, expired, 1, fail=True)
    assert submit(cli, current, 4)["status"] == "DONE"
    with closing(connect(DB)) as db:
        assert (
            db.execute("SELECT state FROM runs WHERE id=?", (expired,)).fetchone()[0]
            == "INTERRUPTED"
        )
        assert db.execute("SELECT SUM(cost_micro) FROM ledger").fetchone()[0] == 0


def test_resumes_interrupted_audit(cli, plan, monkeypatch):
    save(plan)
    cli(*IMPORT)
    key = cli("siguiente")["run_id"]

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(HostEngine, "_audit", interrupt)
        with pytest.raises(KeyboardInterrupt):
            submit(cli, key, 4)
    with closing(connect(DB)) as db:
        db.execute("UPDATE tasks SET lease_until=0 WHERE id='contar'")
    assert cli("siguiente")["task_id"] == "final"
    with closing(connect(DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM deliverables").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM signatures").fetchone()[0] == 2


def test_legacy_remote_blocked_before_reservation(cli, monkeypatch):
    monkeypatch.setenv("COMPANY_API_KEY", "unused-test-placeholder")
    monkeypatch.delenv("COMPANY_HTTP_TIMEOUT")
    monkeypatch.delenv("COMPANY_PRICING_JSON")
    assert "desactivadas" in cli("planificar", "--encargo", "No enviar", fail=True)
    assert "desactivadas" in cli("tick", fail=True)
    with closing(connect(DB)) as db:
        assert not db.execute("SELECT * FROM ledger").fetchall()


def test_raw_adapter_cannot_send_remote():
    from company_agent.config import Config
    from company_agent.core.errors import CompanyError
    from company_agent.llm.base import Request
    from company_agent.llm.openai_compat import OpenAICompatibleProvider

    config = Config(provider="openai", api_key="unused-test-placeholder")
    with pytest.raises(CompanyError, match="desactivadas"):
        OpenAICompatibleProvider(config).generate(Request(1, "gpt-5.4", "p", "analisis", {}))
