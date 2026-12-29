import json
from dataclasses import replace

import pytest

from company_agent.cli.board import resolve
from company_agent.config import Config
from company_agent.core.errors import TemporaryProviderError, ToolError
from company_agent.core.models import digest
from company_agent.core.tick_engine import TickEngine
from company_agent.gates import manager


def test_rejection_minimal_context(engine, pilot, mock):
    assert "REJECTED -> PENDING" in engine.tick()
    first = pilot.execute("SELECT * FROM deliverables").fetchone()
    assert first["sha256"] == digest(first["payload_json"])
    signature = pilot.execute("SELECT * FROM signatures WHERE verdict='REJECTED'").fetchone()
    assert signature["gate"] == "QA_PASS"
    assert "DONE" in engine.tick()
    initial, retry = (call.context for call in mock.calls)
    assert initial["inputs"] == []
    assert set(retry) == {
        "descripcion",
        "instrucciones",
        "contrato",
        "ultimo_rechazado",
        "errores_json",
    }
    for key in ("descripcion", "instrucciones", "contrato"):
        assert initial[key] == retry[key]
    assert retry["ultimo_rechazado"]["payload_json"] == json.loads(first["payload_json"])
    assert retry["errores_json"] == json.loads(signature["errores_json"])
    assert retry["errores_json"][0]["ruta"] == ["productos", 0, "precio_centimos"]
    assert pilot.execute("SELECT COUNT(*) FROM signatures WHERE gate='CEO_OK'").fetchone()[0] == 0


def test_last_rejection_only_after_board(engine, pilot, mock):
    for _ in range(4):
        engine.tick()
    resolve(pilot, 1, "revisar")
    pilot.execute("""UPDATE signatures SET errores_json='[{"ultima":true}]'
                     WHERE run_id=4 AND gate='QA_PASS'""")
    engine.tick()
    context = mock.calls[-1].context
    assert context["errores_json"] == [{"ultima": True}]
    assert "inputs" not in context and len(context) == 5
    assert "revisar" in context["instrucciones"]
    assert "piloto" in engine.tick()
    assert {d["tipo_esquema"] for d in mock.calls[-1].context["inputs"]} == {"acceso", "catalogo"}


@pytest.mark.parametrize("damage", ["signature", "delivery", "pointer", "output", "hash"])
def test_corrupt_retry_stops(engine, pilot, mock, damage):
    engine.tick()
    if damage == "signature":
        pilot.execute("DELETE FROM signatures WHERE verdict='REJECTED'")
    elif damage == "delivery":
        pilot.execute("PRAGMA foreign_keys=OFF")
        pilot.execute("DELETE FROM deliverables")
        pilot.execute("PRAGMA foreign_keys=ON")
    elif damage == "pointer":
        pilot.execute("UPDATE tasks SET retry_from_id=NULL")
    elif damage == "output":
        pilot.execute("UPDATE tasks SET output_id=NULL")
    else:
        pilot.execute("UPDATE deliverables SET payload_json='{}'")
    assert "DATA_ERROR -> BLOCKED" in engine.tick()
    assert len(mock.calls) == 1
    assert pilot.execute("SELECT state FROM ledger WHERE run_id=2").fetchone()[0] == "RELEASED"


@pytest.mark.parametrize("limit", ["global_micro", "daily_micro"])
def test_budget_rollback_adjustment_resume(limit, engine, pilot, mock, now):
    pilot.execute(f"UPDATE budget SET {limit}=99")
    assert engine.tick().startswith("BUDGET")
    assert not mock.calls and not pilot.in_transaction
    assert not pilot.execute("SELECT * FROM runs").fetchall()
    pilot.execute(f"UPDATE budget SET {limit}=160")
    engine.tick()
    engine.tick()
    assert engine.tick().startswith("BUDGET")
    assert len(mock.calls) == 2
    assert tuple(
        pilot.execute("SELECT SUM(cost_micro),SUM(estimate_micro) FROM ledger").fetchone()
    ) == (120, 200)
    now[0] += 86400
    if limit == "global_micro":
        assert engine.tick().startswith("BUDGET")
        pilot.execute("UPDATE budget SET global_micro=500")
    assert "acceso" in engine.tick()


def test_no_open_transaction_and_actual_model(engine, pilot, mock, monkeypatch):
    generate = mock.generate

    def invoke(request):
        assert not pilot.in_transaction
        assert pilot.execute("SELECT state FROM ledger").fetchone()[0] == "RESERVED"
        return replace(generate(request), actual_model="mock-v2")

    def check(review):
        assert not pilot.in_transaction
        assert pilot.execute("SELECT state FROM ledger").fetchone()[0] == "SETTLED"
        return manager.qa(review)

    monkeypatch.setattr(mock, "generate", invoke)
    monkeypatch.setitem(manager.GATES, "QA_PASS", manager.Gate(check, deterministic=True))
    assert "REJECTED" in engine.tick()
    row = pilot.execute("SELECT evidence_json FROM signatures WHERE gate='AUTHOR'").fetchone()
    assert json.loads(row[0])["modelo"] == "mock-v2"


def test_fits_lower_priority_route(engine, pilot, mock):
    pilot.execute("UPDATE budget SET daily_micro=120")
    pilot.execute("UPDATE employees SET model='premium' WHERE id='editor'")
    engine.router.providers["premium"] = (mock, 200)
    assert "acceso" in engine.tick()
    assert len(mock.calls) == 1
    assert engine.tick().startswith("BUDGET")


def test_missing_latest_signature_no_fallback(engine, pilot, mock):
    for _ in range(4):
        engine.tick()
    resolve(pilot, 1, "corregir")
    pilot.execute("DELETE FROM signatures WHERE run_id=4 AND verdict='REJECTED'")
    assert "BLOCKED" in engine.tick()
    assert len(mock.calls) == 4


def test_provider_backoff(engine, pilot, mock, now, monkeypatch):
    pilot.execute("UPDATE tasks SET next_attempt_at=? WHERE id='acceso'", (now[0] + 300,))

    def fail(request):
        raise TemporaryProviderError("secret=do-not-log")

    monkeypatch.setattr(mock, "generate", fail)
    assert "PROVIDER_ERROR -> PENDING" in engine.tick()
    assert "secret" not in pilot.execute("SELECT error_json FROM runs").fetchone()[0]
    assert engine.tick() == "IDLE"
    now[0] += 1
    assert "PROVIDER_ERROR -> AWAITING_BOARD" in engine.tick()
    assert not pilot.execute("SELECT * FROM signatures").fetchall()
    assert pilot.execute("SELECT SUM(rejections) FROM tasks").fetchone()[0] == 0
    resolve(pilot, 1, "revisar")
    assert pilot.execute("SELECT verdict FROM signatures").fetchone()[0] == "RESOLVED"


def test_audit_tool_error(engine, pilot, monkeypatch):
    def fail(review):
        raise ToolError("secret")

    monkeypatch.setitem(manager.GATES, "QA_PASS", manager.Gate(fail, deterministic=True))
    pilot.execute("""UPDATE tasks SET gates_json='["CEO_OK","AUTHOR","QA_PASS"]'
                     WHERE id='productos'""")
    assert "TOOL_ERROR -> AWAITING_BOARD" in engine.tick()
    assert pilot.execute("SELECT state FROM ledger").fetchone()[0] == "SETTLED"
    assert "secret" not in pilot.execute("SELECT error_json FROM runs").fetchone()[0]
    assert [
        tuple(row) for row in pilot.execute("SELECT gate,verdict FROM signatures ORDER BY id")
    ] == [("AUTHOR", "APPROVED"), ("QA_PASS", "ERROR"), ("CEO_OK", "SKIPPED")]


def test_crash_before_save(engine, pilot, mock, now, monkeypatch):
    pilot.execute("UPDATE tasks SET next_attempt_at=? WHERE id='acceso'", (now[0] + 300,))

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("company_agent.db.repositories.save_delivery", interrupt)
        with pytest.raises(KeyboardInterrupt):
            engine.tick()
    assert len(mock.calls) == 1
    assert engine.tick() == "IDLE"
    now[0] += Config().lease_seconds
    resumed = TickEngine(pilot, router=engine.router, clock=engine.clock)
    assert "REJECTED" in resumed.tick()
    assert len(mock.calls) == 2
    assert pilot.execute("SELECT state FROM runs WHERE id=1").fetchone()[0] == "INTERRUPTED"
    assert pilot.execute("SELECT state FROM ledger WHERE run_id=1").fetchone()[0] == "UNCERTAIN"
    assert not pilot.execute("SELECT id FROM tasks WHERE lease_owner IS NOT NULL").fetchall()


def test_crash_after_save(engine, pilot, mock, now, monkeypatch):
    def interrupt(review):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setitem(manager.GATES, "QA_PASS", manager.Gate(interrupt, deterministic=True))
        with pytest.raises(KeyboardInterrupt):
            engine.tick()
    now[0] += Config().lease_seconds
    assert "REJECTED" in engine.tick()
    assert len(mock.calls) == 1
    assert pilot.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    assert pilot.execute("SELECT COUNT(*) FROM signatures").fetchone()[0] == 2


def test_repeated_expiry_escalates(engine, pilot, now):
    for _ in range(2):
        assert engine._claim()[0] == "productos"
        now[0] += Config().lease_seconds
        engine.recover()
    assert (
        pilot.execute("SELECT state FROM tasks WHERE id='productos'").fetchone()[0]
        == "AWAITING_BOARD"
    )
    assert pilot.execute("SELECT COUNT(*) FROM ledger WHERE state='UNCERTAIN'").fetchone()[0] == 2


def test_delayed_audit_retry(engine, pilot, now):
    engine.config = Config(backoff_seconds=7)
    assert "productos" in engine.tick()
    assert "acceso" in engine.tick()
    assert engine.tick() == "IDLE"
    now[0] += 7
    assert "productos · DONE" in engine.tick()
