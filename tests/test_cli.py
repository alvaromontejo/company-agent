from contextlib import closing

import pytest

from company_agent.cli.main import main
from company_agent.db.connection import connect


def test_pilot_cli(tmp_path, capsys):
    path = str(tmp_path / "cli.sqlite3")

    def cli(*args):
        assert main(["--db", path, *args]) == 0
        return capsys.readouterr().out

    cli("init")
    cli("piloto")
    cli("presupuesto", "--diario", "0")
    assert "BUDGET" in cli("tick")
    cli("presupuesto", "--diario", "500")
    assert "AWAITING_BOARD" in cli("tick", "-n", "20")
    assert "AWAITING_BOARD" in cli("estado")
    case = cli("consejo")
    assert all(s in case for s in ["Posturas", "CEO", "corregir", "revisar", "ambito"])
    with pytest.raises(SystemExit):
        cli("resolver", "1", "ignorar")
    assert "OPEN" in cli("consejo")
    assert "RESOLVED" in cli("resolver", "1", "corregir")
    assert "BOARD RESOLVED" in cli("entrega", "4")
    with pytest.raises(SystemExit):
        cli("resolver", "1", "corregir")
    assert "piloto · AWAITING_BOARD" in cli("tick", "-n", "10")
    cli("presupuesto", "--diario", "2000")
    board = cli("consejo")
    assert "CEO_OK" in board
    case_id = 2
    assert "RESOLVED" in cli("resolver", str(case_id), "corregir")
    assert "piloto · DONE" in cli("tick", "-n", "10")
    assert "CEO_OK APPROVED" in cli("entrega", "7")
    assert "Sin escalaciones" in cli("consejo")
    summary = cli("informe")
    assert "cerradas (3)" in summary and "QA_PASS · 3" in summary
    assert "Catálogo interno | mock-v1" in summary
    with closing(connect(path)) as db:
        assert tuple(db.execute("SELECT state,decision FROM escalations").fetchone()) == (
            "RESOLVED",
            "corregir",
        )
        assert (
            db.execute("SELECT COUNT(*) FROM runs WHERE finished_at IS NOT NULL").fetchone()[0] == 7
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
