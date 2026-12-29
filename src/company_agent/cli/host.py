"""Operaciones locales de la skill. El único canal de datos es JSON."""

import json
import time

from ..core.errors import CompanyError
from ..core.host import HostEngine
from ..core.models import canonical, digest
from ..core.plan_contract import PLAN_SCHEMA, decode_plan
from ..core.planner import persist_plan

COMMANDS = {"contexto-planificacion", "importar-plan", "kickoff", "aprobar-kickoff", "siguiente", "entregar"}


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise CompanyError(f"Clave JSON duplicada {key!r}")
        result[key] = value
    return result


def read_json(path):
    try:
        text = path.read_text(encoding="utf-8-sig")
        value = json.loads(text, object_pairs_hook=_unique)
        canonical(value).encode("utf-8")
        return value
    except json.JSONDecodeError as exc:
        raise CompanyError(
            f"JSON inválido en {path}, línea {exc.lineno}, columna {exc.colno} · {exc.msg}"
        ) from None
    except (OSError, ValueError, RecursionError) as exc:
        raise CompanyError(f"No se pudo leer {path} como JSON UTF-8 · {exc}") from None


def _planning_info(db, config):
    employees = []
    for row in db.execute("SELECT * FROM employees ORDER BY id"):
        employee = dict(row)
        employee["tools"] = json.loads(employee.pop("tools_json"))
        employees.append(employee)
    return {
        "departments": [dict(r) for r in db.execute("SELECT * FROM departments ORDER BY id")],
        "employees": employees,
        "tasks": [
            dict(r) for r in db.execute("SELECT id,kind,state,output_id FROM tasks ORDER BY id")
        ],
        "gate_policies": {
            kind: json.loads(gates)
            for kind, gates in db.execute("SELECT kind,gates_json FROM gate_policies ORDER BY kind")
        },
        "max_tasks": config.max_tasks,
        "max_depth": config.max_depth,
        "plan_schema": PLAN_SCHEMA,
    }


def execute_host(db, args, config):
    match args.command:
        case "contexto-planificacion":
            output = _planning_info(db, config)
        case "importar-plan":
            data = read_json(args.archivo)
            plan = decode_plan(db, data)
            order = persist_plan(db, plan, config, dry_run=args.dry_run)
            output = {
                "status": "VALIDATED" if args.dry_run else "COMMITTED",
                "departments": [d.id for d in plan.departments],
                "employees": [e.id for e in plan.employees],
                "tasks": [t.id for t in plan.tasks],
                "dependencies": data["dependencies"],
                "orden_topologico": order,
            }
        case "kickoff":
            data = read_json(args.archivo)
            specification = data.get("pliego") if isinstance(data, dict) else None
            required = {"requisitos_usuario", "requisitos_propuestos", "no_alcance", "criterios_aceptacion", "riesgos"}
            if not isinstance(specification, dict) or set(specification) != required:
                raise CompanyError("Kick-Off requiere pliego estructurado con requisitos_usuario, requisitos_propuestos, no_alcance, criterios_aceptacion y riesgos")
            if not all(isinstance(specification[k], list) and specification[k] for k in required):
                raise CompanyError("Cada sección del pliego debe ser una lista no vacía")
            profile = args.perfil or data.get("perfil", "estudio")
            if profile not in {"rapido", "estandar", "estudio"}:
                raise CompanyError("Perfil válido: rapido, estandar o estudio")
            plan = decode_plan(db, data.get("plan"))
            policy = data.get("politica", {})
            defaults = {"rapido": {"min_tasks": 3, "min_polish_rounds": 0}, "estandar": {"min_tasks": 12, "min_polish_rounds": 1}, "estudio": {"min_tasks": 20, "min_polish_rounds": 2}}
            minimum = policy.get("min_tasks", defaults[profile]["min_tasks"])
            if not isinstance(minimum, int) or minimum < 1:
                raise CompanyError("politica.min_tasks debe ser un entero positivo")
            if len(plan.tasks) < minimum:
                raise CompanyError(f"WBS insuficiente para perfil {profile}: mínimo {minimum} tareas")
            phases = ("kickoff", "mvp", "pulido", "cierre")
            if any(not any(t.kind == "hito" and phase in (t.id + " " + t.description).lower() for t in plan.tasks) for phase in phases):
                raise CompanyError("El plan requiere hitos identificables para kickoff, mvp, pulido y cierre")
            dependencies = [edge for edge in plan.dependencies if edge.needs_task]
            if len(plan.tasks) > 2 and len(dependencies) >= len(plan.tasks) - 1:
                degree = {task.id: 0 for task in plan.tasks}
                for edge in dependencies:
                    degree[edge.task] = degree.get(edge.task, 0) + 1
                if max(degree.values(), default=0) <= 1:
                    raise CompanyError("WBS lineal: añade ramas paralelas con dependencias reales")
            order = persist_plan(db, plan, config, dry_run=True, strict_profile=profile)
            now = int(time.time())
            planning_id = db.execute("INSERT INTO planning_runs(attempt,dry_run,brief_sha256,requested_model,actual_model,state,started_at,lease_until,finished_at) VALUES(1,0,?,'codex-host','codex-host','RECEIVED',?,?,?)", (digest(canonical(specification)), now, now + 3600, now)).lastrowid
            persist_plan(db, plan, config, planning_id=planning_id, strict_profile=profile)
            values = (profile, int(args.stop_after_kickoff), int(not args.stop_after_kickoff), canonical(specification), minimum, policy.get("min_polish_rounds", defaults[profile]["min_polish_rounds"]), policy.get("min_issues_found", 5), policy.get("min_score", 8), policy.get("max_polish_rounds", 4))
            db.execute("UPDATE project_settings SET profile=?,strict_kickoff=1,stop_after_kickoff=?,kickoff_approved=?,specification_json=?,min_tasks=?,min_polish_rounds=?,min_issues_found=?,min_score=?,max_polish_rounds=? WHERE id=1", values)
            if args.stop_after_kickoff:
                db.execute("UPDATE tasks SET state='AWAITING_BOARD' WHERE kind='hito' AND (lower(id) LIKE '%kickoff%' OR lower(description) LIKE '%kickoff%')")
            output = {"status": "AWAITING_BOARD" if args.stop_after_kickoff else "COMMITTED", "profile": profile, "pliego": specification, "tasks": len(plan.tasks), "orden_topologico": order}
        case "aprobar-kickoff":
            cur = db.execute("UPDATE project_settings SET kickoff_approved=1 WHERE id=1 AND strict_kickoff=1 AND stop_after_kickoff=1 AND kickoff_approved=0")
            if not cur.rowcount:
                raise CompanyError("No hay un Kick-Off pendiente de aprobación")
            db.execute("UPDATE tasks SET state='PENDING' WHERE state='AWAITING_BOARD' AND kind='hito' AND (lower(id) LIKE '%kickoff%' OR lower(description) LIKE '%kickoff%')")
            output = {"status": "APPROVED", "approver": "BOARD"}
        case "siguiente":
            output = HostEngine(db, config).next_task()
        case "entregar":
            output = HostEngine(db, config).submit(args.run_id, read_json(args.archivo))
    print(json.dumps(output, allow_nan=False))
