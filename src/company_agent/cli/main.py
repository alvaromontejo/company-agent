import argparse
import json
import os
import sqlite3
import sys
import shutil
import importlib.metadata
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from ..agents.ceo import pilot_plan
from ..config import Config
from ..core.errors import CompanyError
from ..core.planner import persist_plan
from ..core.planning import plan_brief
from ..core.tick_engine import TickEngine
from ..db.connection import connect, initialize
from .blocked import list_blocked, unblock
from .board import list_open, resolve
from .host import COMMANDS, execute_host
from .morning_report import report


def parser():
    cli = argparse.ArgumentParser(prog="company-agent", description="Fábrica multiagente local")
    cli.add_argument("--db", default=os.getenv("COMPANY_DB", ".company-agent/erp.db"))
    cli.add_argument(
        "--provider", choices=("mock", "openai"), help="Proveedor para planificar o ejecutar"
    )
    cli.add_argument("--allow-mock-ceo", action="store_true", help="Permitir CEO_OK simulado y marcarlo en auditoría")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Crear tablas y departamentos base")
    commands.add_parser(
        "contexto-planificacion", help="Consultar organigrama, límites y esquema de Plan en JSON"
    )
    local = commands.add_parser(
        "importar-plan", help="Validar y guardar el plan de Codex sin proveedor"
    )
    local.add_argument("--archivo", type=Path, required=True)
    local.add_argument("--dry-run", action="store_true", help="Validar sin modificar la base")
    kickoff = commands.add_parser("kickoff", help="Registrar pliego estructurado y WBS")
    kickoff.add_argument("--archivo", type=Path, required=True)
    kickoff.add_argument("--perfil", choices=("rapido", "estandar", "estudio"))
    kickoff.add_argument("--stop-after-kickoff", action="store_true")
    commands.add_parser("aprobar-kickoff", help="Aprobar explícitamente el Kick-Off")
    commands.add_parser("siguiente", help="Reclamar una tarea para Codex y emitir su contexto JSON")
    submit = commands.add_parser("entregar", help="Registrar y auditar la respuesta local de Codex")
    submit.add_argument("--run-id", required=True, type=int)
    submit.add_argument("--archivo", required=True, type=Path)
    commands.add_parser("piloto", help="Planificar el Proyecto Piloto Cero")
    planning = commands.add_parser("planificar", help="Pedir al CEO un plan para un encargo")
    source = planning.add_mutually_exclusive_group(required=True)
    source.add_argument("--encargo")
    source.add_argument("--archivo", type=Path)
    planning.add_argument(
        "--dry-run",
        action="store_true",
        help="Validar sin guardar el plan. El consumo sí se registra.",
    )
    tick = commands.add_parser("tick", help="Ejecutar hasta N intentos elegibles")
    tick.add_argument("-n", "--numero", type=int, default=1)
    commands.add_parser("estado", help="Consultar tareas y ejecuciones")
    commands.add_parser("bloqueadas", help="Inspeccionar bloqueos de datos")
    unlock = commands.add_parser("desbloquear", help="Verificar y reactivar una tarea bloqueada")
    unlock.add_argument("tarea")
    unlock.add_argument("--motivo", required=True)
    run = commands.add_parser("ejecucion", help="Ver la configuración registrada de un intento")
    run.add_argument("id", type=int)
    commands.add_parser("consejo", help="Listar escalaciones abiertas y opciones")
    resolution = commands.add_parser("resolver", help="Registrar una decisión y reactivar la rama")
    resolution.add_argument("id", type=int)
    resolution.add_argument("decision")
    commands.add_parser("informe", help="Mostrar informe matutino")
    report_cmd = commands.add_parser("report", help="Generar informe auditable Markdown y JSON")
    report_cmd.add_argument("--json", type=Path, default=Path("company-agent-report.json"))
    report_cmd.add_argument("--markdown", type=Path, default=Path("company-agent-report.md"))
    commands.add_parser("doctor", help="Diagnosticar paquete, PATH y esquema SQLite")
    commands.add_parser("close", help="Cerrar el expediente tras verificar tareas y escalaciones")
    delivery = commands.add_parser("entrega", help="Ver un entregable y sus firmas")
    delivery.add_argument("id", type=int)
    limits = commands.add_parser("presupuesto", help="Ver o ajustar topes en microunidades")
    limits.add_argument("--global", dest="total", type=int)
    limits.add_argument("--diario", type=int)
    return cli


def status(db):
    for row in db.execute("SELECT * FROM planning_runs ORDER BY id"):
        print(
            f"Planificación #{row['id']} | {row['state']} | {row['requested_model']} | intento {row['attempt']}"
        )
    print("Tarea | Estado | Agente | Salida | Próximo intento (Unix)")
    for r in db.execute("SELECT * FROM tasks ORDER BY priority DESC,id"):
        print(
            f"{r['id']} | {r['state']} | {r['employee_id']} | {r['output_id'] or '-'} | "
            f"{r['next_attempt_at'] if r['state'] == 'PENDING' else '-'}"
        )
    print("Ejecución | Tarea | Estado | Modelo solicitado/real | Error")
    for r in db.execute("SELECT * FROM runs ORDER BY id"):
        print(
            f"#{r['id']} | {r['task_id']} | {r['state']} | "
            f"{r['requested_model']}/{r['actual_model'] or '-'} | {r['error_json'] or '-'}"
        )


def execute(db, args, config):
    if args.command != "init" and db.execute("PRAGMA user_version").fetchone()[0] != 4:
        raise CompanyError(
            "Ejecuta init sobre esta base para actualizar el esquema sin borrar su historial"
        )
    if args.command in COMMANDS:
        return execute_host(db, args, config)
    match args.command:
        case "init":
            initialize(db, config)
            print("Base inicializada", args.db)
        case "piloto":
            persist_plan(db, pilot_plan(), config)
            print("Proyecto Piloto Cero planificado.")
        case "planificar":
            try:
                brief = (
                    args.archivo.read_text(encoding="utf-8-sig") if args.archivo else args.encargo
                )
            except (OSError, UnicodeError):
                raise CompanyError("No se pudo leer el archivo de encargo en UTF-8") from None
            plan, order = plan_brief(db, brief, config, dry_run=args.dry_run)
            print(
                "Plan validado sin guardar. Consumo registrado."
                if args.dry_run
                else "Plan guardado."
            )
            print("Departamentos", len(plan.departments))
            for d in plan.departments:
                print(f"  {d.id} | {d.name} | superior {d.parent}")
            print("Empleados", len(plan.employees))
            for e in plan.employees:
                print(f"  {e.id} | {e.rank} | {e.department} | {e.tier}")
            print("Tareas", len(plan.tasks))
            for t in plan.tasks:
                print(f"  {t.id} | {t.kind} | {t.employee} | {t.description}")
            print("Dependencias", len(plan.dependencies))
            for d in plan.dependencies:
                print(f"  {d.task} depende de {d.needs_task or d.needs_output}")
            print("Orden topológico", " -> ".join(order))
        case "tick":
            if args.numero < 1:
                raise CompanyError("El número de ticks debe ser positivo")
            engine = TickEngine(db, config)
            for _ in range(args.numero):
                outcome = engine.tick()
                print(outcome)
                if outcome.startswith(("IDLE", "BUDGET")):
                    break
        case "estado":
            status(db)
        case "bloqueadas":
            list_blocked(db)
        case "desbloquear":
            unblock(db, args.tarea, args.motivo)
        case "ejecucion":
            run = db.execute("SELECT * FROM runs WHERE id=?", (args.id,)).fetchone()
            if not run:
                raise CompanyError("Ejecución inexistente")
            print(f"#{args.id} · {run['task_id']} · {run['employee_id']} · {run['state']}")
            print(f"Modelo {run['requested_model']} / {run['actual_model'] or '-'}")
            snapshot = json.loads(run["config_json"])
            if "prompt" not in snapshot:
                print("Ejecución histórica sin registro del prompt ni del esquema.")
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
            if run["error_json"]:
                print(run["error_json"])
        case "consejo":
            list_open(db)
        case "resolver":
            resolve(db, args.id, args.decision)
        case "informe":
            report(db)
        case "report":
            from .morning_report import write_report
            data, markdown = write_report(db)
            args.json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            args.markdown.write_text(markdown, encoding="utf-8")
            print(f"JSON {args.json.resolve()}\nMarkdown {args.markdown.resolve()}")
        case "doctor":
            package = __import__("company_agent")
            active = Path(package.__file__).resolve()
            entry = shutil.which("company-agent")
            installations = sorted({str(Path(dist.locate_file("")).resolve()) for dist in importlib.metadata.distributions() if dist.metadata.get("Name", "").lower().replace("_", "-") == "company-agent"})
            print(f"company-agent {package.__version__}")
            print(f"Paquete activo: {active}")
            print(f"Ejecutable en uso: {Path(sys.argv[0]).resolve()}")
            print(f"Ejecutable PATH: {Path(entry).resolve() if entry else 'no encontrado'}")
            print(f"Instalaciones Python: {', '.join(installations) if installations else 'sin metadata'}")
            print(f"Python: {Path(sys.executable).resolve()}")
            print(f"Esquema erp.db: v{db.execute('PRAGMA user_version').fetchone()[0]}")
            print(f"Migraciones: {'OK' if db.execute('PRAGMA foreign_key_check').fetchone() is None else 'ERROR'}")
        case "close":
            unfinished = db.execute("SELECT COUNT(*) FROM tasks WHERE state<>'DONE'").fetchone()[0]
            open_cases = db.execute("SELECT COUNT(*) FROM escalations WHERE state='OPEN'").fetchone()[0]
            if not db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]:
                raise CompanyError("No hay tareas planificadas para cerrar")
            if unfinished or open_cases:
                raise CompanyError(f"Cierre bloqueado: tareas no cerradas={unfinished}, escalaciones abiertas={open_cases}")
            db.execute("UPDATE project_settings SET closed=1 WHERE id=1")
            print("CLOSED · expediente completo y sin escalaciones abiertas")
        case "entrega":
            row = db.execute("SELECT * FROM deliverables WHERE id=?", (args.id,)).fetchone()
            if not row:
                raise CompanyError("Entrega inexistente")
            print(f"{row['task_id']} v{row['version']} · {row['tipo_esquema']}")
            print(row["informe_humano"], row["payload_json"], row["sha256"], sep="\n")
            for s in db.execute(
                "SELECT * FROM signatures WHERE deliverable_id=? ORDER BY id", (args.id,)
            ):
                print(s["gate"], s["verdict"], s["notes"], s["errores_json"], s["evidence_json"])
                if s["signed_rank"]:
                    print(
                        "  Firma",
                        s["signed_by_employee_id"] or "-",
                        s["signed_department_name"] or "-",
                        s["signed_rank"],
                        sep=" | ",
                    )
        case "presupuesto":
            db.execute(
                """UPDATE budget SET global_micro=COALESCE(?,global_micro),
                          daily_micro=COALESCE(?,daily_micro) WHERE id=1""",
                (args.total, args.diario),
            )
            total, daily = db.execute("SELECT global_micro,daily_micro FROM budget").fetchone()
            print(f"Global {total} · Diario {daily} (micro)")


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    try:
        if args.command in ("tick", "planificar") or (args.command == "init" and args.provider):
            config = Config.from_env(args.provider)
        else:
            config = Config.from_env("mock")
        if args.command in COMMANDS and "COMPANY_LEASE_SECONDS" not in os.environ:
            config = replace(config, lease_seconds=3600)
        config = replace(config, allow_mock_ceo=args.allow_mock_ceo)
        if args.command == "init":
            Path(args.db).parent.mkdir(parents=True, exist_ok=True)
        if args.command != "init" and not Path(args.db).is_file():
            raise CompanyError("Falta inicializar la base de datos con init")
        with closing(connect(args.db, migrate=args.command not in COMMANDS)) as db:
            execute(db, args, config)
    except (CompanyError, sqlite3.Error, ValueError, OSError, OverflowError) as exc:
        cli.error(str(exc))
    return 0
