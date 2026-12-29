"""Todas las llamadas HTTP se quedan en loopback o se sustituyen en memoria."""

import json
import shutil
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import URLError

import pytest

from company_agent.cli.main import main
from company_agent.config import Config
from company_agent.core.errors import (
    CompanyError,
    PlanError,
    ProviderError,
    TemporaryProviderError,
)
from company_agent.core.models import canonical
from company_agent.core.plan_contract import decode_plan
from company_agent.core.planning import plan_brief
from company_agent.core.tick_engine import TickEngine
from company_agent.db.connection import connect, initialize
from company_agent.llm.base import Request
from company_agent.llm.openai_compat import OpenAICompatibleProvider
from company_agent.llm.routing import Router

KEY = "test-only-private-marker"
PRICES = canonical(
    {
        name: {"in_micro_per_1k": 300, "out_micro_per_1k": 1200, "estimate_micro": 1000}
        for name in ("economico", "normal", "potente")
    }
)


def reply(payload=None, kind="catalogo", **overrides):
    data = {
        "informe_humano": "Listo",
        "tipo_esquema": kind,
        "payload_json": payload
        if payload is not None
        else {"productos": [{"sku": "X", "precio_centimos": 5}]},
    }
    envelope = {
        "model": "version-real",
        "choices": [{"finish_reason": "stop", "message": {"content": canonical(data)}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45},
    }
    return canonical({**envelope, **overrides}).encode()


@pytest.fixture
def endpoint(monkeypatch):
    calls = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(
                (
                    self.path,
                    self.headers.get("Authorization"),
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            code, body = responses.pop(0)
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Diagnostic", KEY)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        for name, value in {
            "PROVIDER": "openai",
            "API_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1/",
            "API_KEY": KEY,
            "MODEL_BASIC": "economico",
            "MODEL_MID": "normal",
            "MODEL_HIGH": "potente",
            "PRICING_JSON": PRICES,
            "HTTP_TIMEOUT": "3",
            "JSON_MODE": "true",
        }.items():
            monkeypatch.setenv("COMPANY_" + name, value)
        try:
            yield calls, responses
        finally:
            server.shutdown()
            thread.join()


def test_http_success_and_tier_config(endpoint, pilot):
    calls, responses = endpoint
    config = Config.from_env()
    assert KEY not in repr(config)
    router = Router.from_config(config)
    assert [router.resolve(t, "auto")[0] for t in ("basic", "mid", "high")] == [
        "economico",
        "normal",
        "potente",
    ]
    responses.append((200, reply()))
    assert "DONE" in TickEngine(pilot, config).tick()
    ((path, auth, request),) = calls
    assert path == "/v1/chat/completions" and auth == "Bearer " + KEY
    assert request["model"] == "economico" and request["response_format"] == {"type": "json_object"}
    assert "informe_humano" in request["messages"][0]["content"]
    assert tuple(
        pilot.execute("SELECT cost_micro,tokens_in,tokens_out,state FROM ledger").fetchone()
    ) == (90, 120, 45, "SETTLED")
    assert tuple(pilot.execute("SELECT requested_model,actual_model FROM runs").fetchone()) == (
        "economico",
        "version-real",
    )
    assert KEY not in "\n".join(pilot.iterdump())


def test_unauthenticated_local_no_format_zero(endpoint, monkeypatch):
    calls, responses = endpoint
    monkeypatch.delenv("COMPANY_API_KEY")
    monkeypatch.delenv("COMPANY_PRICING_JSON")
    monkeypatch.setenv("COMPANY_JSON_MODE", "false")
    responses.append((200, reply()))
    config = Config.from_env()
    result = OpenAICompatibleProvider(config).generate(
        Request(1, "normal", "prompt", "catalogo", {})
    )
    assert result.cost_micro == 0 and calls[0][1] is None
    assert "response_format" not in calls[0][2]


@pytest.mark.parametrize(
    ("code", "body", "temporary"),
    [
        (429, KEY.encode(), True),
        (500, b"error", True),
        (503, b"", True),
        (400, b"bad", False),
        (401, KEY.encode(), False),
        (403, b"", False),
        (404, b"", False),
        (200, b"{broken", False),
        (200, reply(choices=[{"finish_reason": "length"}]), False),
        (200, reply(usage={}), False),
        (200, reply(choices=[]), False),
        (200, reply(choices=[{"finish_reason": "stop", "message": {"content": "{}"}}]), False),
        (200, reply({"echo": KEY}), False),
    ],
)
def test_error_mapping_and_budget(endpoint, pilot, now, code, body, temporary):
    calls, responses = endpoint
    config = Config.from_env()
    provider = OpenAICompatibleProvider(config)
    responses.extend([(code, body), (code, body)])
    with pytest.raises(ProviderError) as err:
        provider.generate(Request(1, "normal", "p", "catalogo", {}))
    assert type(err.value) is (TemporaryProviderError if temporary else ProviderError)
    assert KEY not in str(err.value)
    engine = TickEngine(pilot, config, clock=lambda: now[0])
    assert "PROVIDER_ERROR" in engine.tick()
    assert pilot.execute("SELECT state FROM ledger").fetchone()[0] == (
        "RELEASED" if temporary else "UNCERTAIN"
    )
    state, when = pilot.execute(
        "SELECT state,next_attempt_at FROM tasks WHERE id='productos'"
    ).fetchone()
    if temporary:
        assert state == "PENDING" and when > now[0]
    else:
        assert state == "AWAITING_BOARD"
    assert len(calls) == 2 and KEY not in "\n".join(pilot.iterdump())


@pytest.mark.parametrize("error", [TimeoutError(KEY), URLError(KEY), ConnectionRefusedError(KEY)])
def test_transport_errors(endpoint, pilot, monkeypatch, error):
    config = Config.from_env()
    router = Router.from_config(config)
    provider = router.route("economico")[0]

    def fail(_request, timeout):
        assert timeout == 3 and not pilot.in_transaction
        raise error

    monkeypatch.setattr(provider.opener, "open", fail)
    assert "PROVIDER_ERROR -> PENDING" in TickEngine(pilot, config, router).tick()
    assert "TemporaryProviderError" in pilot.execute("SELECT error_json FROM runs").fetchone()[0]
    assert pilot.execute("SELECT state FROM ledger").fetchone()[0] == "RELEASED"
    assert KEY not in "\n".join(pilot.iterdump())


def test_remote_key_required_before_db(tmp_path, monkeypatch, capsys):
    path = tmp_path / "absent.sqlite3"
    monkeypatch.delenv("COMPANY_API_KEY", raising=False)
    monkeypatch.setenv("COMPANY_API_BASE_URL", "https://example.invalid/v1")
    with pytest.raises(CompanyError, match="COMPANY_API_KEY"):
        Config.from_env("openai")
    with pytest.raises(SystemExit):
        main(["--db", str(path), "--provider", "openai", "init"])
    assert "COMPANY_API_KEY" in capsys.readouterr().err and not path.exists()
    assert main(["--db", str(path), "--provider", "mock", "init"]) == 0


def test_http_timeout_and_prices():
    assert Config(lease_seconds=45).http_timeout == 40
    assert Config().http_timeout == 60
    with pytest.raises(CompanyError):
        Config(http_timeout=120)
    config = Config(provider="openai", api_key=KEY)
    assert (
        Router.from_config(config).route("gpt-5.4")[0].prices["gpt-5.4"].cost(1000, 1000) == 17500
    )
    with pytest.raises(CompanyError, match="tarifa"):
        Router.from_config(replace(config, model_mid="unknown"))
    with pytest.raises(CompanyError, match="PRICING"):
        Router.from_config(replace(config, pricing_json="not-json"))


def proposal():
    contract = {
        "type": "object",
        "required": ["texto"],
        "properties": {"texto": {"type": "string"}},
    }
    return {
        "departments": [{"id": "info", "name": "Informes", "parent": "dg"}],
        "employees": [
            {
                "id": "ceo",
                "department": "dg",
                "rank": "CEO",
                "prompt": "Dirige",
                "boss": None,
                "tier": "high",
            },
            {
                "id": "redactor",
                "department": "info",
                "rank": "Autor",
                "prompt": "Redacta",
                "tier": "mid",
            },
        ],
        "tasks": [
            {
                "id": "publicar",
                "kind": "hito",
                "description": "Publicar",
                "instructions": "Consolida",
                "employee": "ceo",
                "schema": contract,
            },
            {
                "id": "borrador",
                "kind": "analisis",
                "description": "Borrador",
                "instructions": "Escribe",
                "employee": "redactor",
                "parent": "publicar",
                "schema": contract,
            },
        ],
        "dependencies": [{"task": "publicar", "needs_task": "borrador"}],
    }


@pytest.mark.parametrize("preview", [True, False])
def test_plan_cli_http_cycle_then_success(endpoint, tmp_path, capsys, preview):
    calls, responses = endpoint
    path = tmp_path / "plans.sqlite3"
    args = ["--db", str(path)]
    main([*args, "init"])
    valid = proposal()
    invalid = deepcopy(valid)
    invalid["dependencies"].append({"task": "borrador", "needs_task": "publicar"})
    responses.extend([(200, reply(invalid, "plan")), (200, reply(valid, "plan"))])
    file = tmp_path / "encargo.txt"
    file.write_text("Preparar informe trimestral", encoding="utf-8")
    main(
        [
            *args,
            "planificar",
            *(["--archivo", str(file), "--dry-run"] if preview else ["--encargo", "Informe"]),
        ]
    )
    out = capsys.readouterr().out
    assert "borrador -> publicar" in out and "Departamentos 1" in out and KEY not in out
    assert len(calls) == 2 and all(r[2]["model"] == "potente" for r in calls)
    initial, retry = [json.loads(c[2]["messages"][1]["content"]) for c in calls]
    assert len(initial["departments"]) == 7 and initial["employees"] == []
    assert {"operativa", "analisis", "integracion", "hito"} <= set(initial["kinds"])
    assert initial["max_tasks"] == 50 and initial["max_depth"] == 5
    assert set(retry) == {"ultimo_plan_rechazado", "error"} and "Ciclo" in retry["error"]
    assert retry["ultimo_plan_rechazado"] == invalid
    with closing(connect(path)) as db:
        assert [r[0] for r in db.execute("SELECT state FROM planning_runs ORDER BY id")] == [
            "REJECTED",
            "VALIDATED" if preview else "COMMITTED",
        ]
        assert (
            db.execute(
                "SELECT SUM(cost_micro) FROM ledger WHERE planning_id IS NOT NULL"
            ).fetchone()[0]
            == 180
        )
        for table, count in {"tasks": 2, "employees": 2, "dependencies": 1}.items():
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == (
                0 if preview else count
            )
        assert db.execute("SELECT COUNT(*) FROM departments").fetchone()[0] == (7 if preview else 8)
        if not preview:
            responses.extend(
                [(200, reply({"texto": "a"}, "analisis")), (200, reply({"texto": "b"}, "hito"))]
            )
            main([*args, "tick", "-n", "3"])
            assert [r[0] for r in db.execute("SELECT requested_model FROM runs ORDER BY id")] == [
                "normal",
                "potente",
            ]
            assert db.execute("SELECT COUNT(*) FROM tasks WHERE state='DONE'").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM tasks WHERE state='AWAITING_BOARD'").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 4
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert KEY not in "\n".join(db.iterdump())


def test_ceo_rejections_stop_at_three(endpoint, db):
    calls, responses = endpoint
    responses.extend([(200, reply({"tasks": []}, "plan"))] * 3)
    with pytest.raises(PlanError, match="tres intentos"):
        plan_brief(db, "Informe", Config.from_env())
    assert len(calls) == 3 and db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert db.execute("SELECT SUM(cost_micro) FROM ledger").fetchone()[0] == 270


def test_ceo_budget_checked_before_each_call(endpoint, db):
    calls, responses = endpoint
    db.execute("UPDATE budget SET daily_micro=1000")
    responses.append((200, reply({"tasks": []}, "plan")))
    with pytest.raises(CompanyError, match="Tope diario"):
        plan_brief(db, "Informe", Config.from_env())
    assert len(calls) == 1 and db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 1


def test_ceo_no_transaction_and_mock_plan(db, monkeypatch):
    router = Router()
    provider = router.route("mock-pro")[0]
    generate = provider.generate

    def check(request):
        assert not db.in_transaction
        assert (
            db.execute(
                "SELECT state FROM ledger WHERE planning_id=?", (request.run_id,)
            ).fetchone()[0]
            == "RESERVED"
        )
        return generate(request)

    monkeypatch.setattr(provider, "generate", check)
    plan, order = plan_brief(db, "Encargo mock", Config(), router=router)
    assert len(order) == len(plan.tasks) == 2
    engine = TickEngine(db, Config(allow_mock_ceo=True))
    for _ in range(2):
        assert "DONE" in engine.tick()


def test_unsafe_plan_rejected(db):
    plan = proposal()
    plan["employees"][0]["tools"] = ["shell"]
    with pytest.raises(PlanError):
        decode_plan(db, plan)
    plan = proposal()
    plan["tasks"][0]["schema"] = {"$ref": "https://example.invalid/file"}
    with pytest.raises(PlanError, match="autocontenido"):
        decode_plan(db, plan)


def test_migration_from_v2(tmp_path):
    source = Path(__file__).resolve().parents[1] / "dist" / "piloto-v2.sqlite3"
    path = tmp_path / "migration.sqlite3"
    if source.is_file():
        shutil.copyfile(source, path)
    else:
        # En un checkout sin dist, reproducir el ledger y los datos de la versión anterior.
        with closing(connect(path)) as db:
            initialize(db)
            db.executescript("""
                DROP TABLE ledger;
                CREATE TABLE ledger(run_id INTEGER PRIMARY KEY REFERENCES runs,day TEXT,state TEXT,
                    estimate_micro INTEGER,cost_micro INTEGER,tokens_in INTEGER,tokens_out INTEGER);
                DROP TABLE planning_runs;
                PRAGMA user_version=2;
            """)
    with closing(sqlite3.connect(path)) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 2
        before = old.execute("SELECT * FROM ledger ORDER BY run_id").fetchall()
        signatures = old.execute("SELECT COUNT(*) FROM signatures").fetchone()
    with closing(connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        initialize(db)
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT run_id,day,state,estimate_micro,cost_micro,tokens_in,tokens_out FROM ledger ORDER BY run_id"
            )
        ] == before
        assert tuple(db.execute("SELECT COUNT(*) FROM signatures").fetchone()) == signatures
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize(("code", "state"), [(401, "UNCERTAIN"), (429, "RELEASED")])
def test_planning_provider_failure(endpoint, db, code, state):
    calls, responses = endpoint
    responses.append((code, KEY.encode()))
    with pytest.raises(CompanyError):
        plan_brief(db, "Encargo", Config.from_env())
    assert len(calls) == 1
    assert db.execute("SELECT state FROM ledger").fetchone()[0] == state
    assert db.execute("SELECT state FROM planning_runs").fetchone()[0] == "PROVIDER_ERROR"
    assert KEY not in "\n".join(db.iterdump())


def test_invalid_contract_retry_and_non_duplicated_charge(endpoint, db):
    calls, responses = endpoint
    wrong = proposal()
    wrong["tasks"][1]["schema"] = {"type": "unknown"}
    responses.extend([(200, reply(wrong, "plan")), (200, reply(proposal(), "plan"))])
    plan_brief(db, "Encargo", Config.from_env())
    assert "Contrato inválido" in json.loads(calls[-1][2]["messages"][-1]["content"])["error"]
    assert db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 2
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("""INSERT INTO ledger(planning_id,day,state,estimate_micro)
                      VALUES(1,'2026-01-01','RESERVED',0)""")


def test_no_spend_if_no_budget(endpoint, db):
    calls, _ = endpoint
    db.execute("UPDATE budget SET global_micro=0")
    with pytest.raises(CompanyError, match="Tope global"):
        plan_brief(db, "Informe", Config.from_env(), dry_run=True)
    assert not calls and not db.execute("SELECT * FROM planning_runs").fetchall()


def test_real_model_price_and_rounding(endpoint):
    _, responses = endpoint
    config = replace(
        Config.from_env(),
        pricing_json=canonical(
            {
                **json.loads(PRICES),
                "version-real": {
                    "in_micro_per_1k": 0.5,
                    "out_micro_per_1k": 20,
                    "estimate_micro": 100,
                },
            }
        ),
    )
    responses.append((200, reply()))
    result = OpenAICompatibleProvider(config).generate(Request(1, "normal", "p", "catalogo", {}))
    assert result.cost_micro == 1
