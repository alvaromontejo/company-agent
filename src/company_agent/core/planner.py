import json
import time
from graphlib import CycleError, TopologicalSorter

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from ..config import DEFAULT_CONFIG
from ..db.connection import transaction
from ..gates.manager import GATES, ordered_gates
from .errors import PlanError, ToolError
from .models import Plan, canonical


def _validate_kind_schema(kind, schema, strict=False):
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    names = set(properties)
    if names in ({"evidencia"}, {"resumen"}) and properties:
        value = properties[next(iter(names))]
        if value.get("type") == "string" and value.get("minLength", 0) < 80:
            raise PlanError(f"Contrato trivial para {kind}: {next(iter(names))} genérico")
    if strict and kind in {"analisis", "operativa", "integracion", "revision", "hito"}:
        concrete = {"artefactos", "archivos", "rutas", "metricas", "comprobaciones", "resultados", "issues", "criterios", "pruebas"}
        if len(names) < 2 or not (names & concrete):
            raise PlanError(f"Contrato de {kind} insuficiente: exige campos tipados y evidencia concreta")
        required = set(schema.get("required", []))
        evidence_fields = required & concrete
        if not evidence_fields:
            raise PlanError(f"Contrato de {kind} debe exigir evidencia concreta")
        if kind in {"integracion", "hito"} and not {"quality_scores", "issues"}.issubset(names):
            raise PlanError(f"Contrato de {kind} debe declarar quality_scores e issues para CRITIC_PASS")
        if kind in {"integracion", "hito"} and not {"quality_scores", "issues"}.issubset(required):
            raise PlanError(f"Contrato de {kind} debe exigir quality_scores e issues para CRITIC_PASS")


def _order(graph, label):
    try:
        return list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise PlanError(f"Ciclo en {label} {exc.args[1]}") from exc


def _validate(db, plan, config, strict_profile=None):
    settings = db.execute("SELECT profile,strict_kickoff FROM project_settings WHERE id=1").fetchone()
    profile, strict = (settings[0], bool(settings[1])) if settings else ("rapido", False)
    if strict_profile:
        profile, strict = strict_profile, True
    policies = dict(db.execute("SELECT kind,gates_json FROM gate_policies"))
    departments = {r[0] for r in db.execute("SELECT id FROM departments")}
    names = {r[0] for r in db.execute("SELECT name FROM departments")}
    employees = {r[0] for r in db.execute("SELECT id FROM employees")}
    for d in plan.departments:
        if d.id in departments or d.parent not in departments or d.name in names:
            raise PlanError(f"Departamento duplicado o padre inexistente para {d.id}")
        departments.add(d.id)
        names.add(d.name)
    for employee in plan.employees:
        if employee.id in employees or employee.department not in departments:
            raise PlanError(f"Empleado duplicado o departamento inexistente para {employee.id}")
        if employee.boss is not None and employee.boss not in employees:
            raise PlanError(f"Jefe inexistente {employee.boss} para {employee.id}")
        employees.add(employee.id)
    existing = {r["id"]: r for r in db.execute("SELECT id,parent_id,input_id,state FROM tasks")}
    parents = {key: row["parent_id"] for key, row in existing.items()}
    if strict:
        minimum = {"rapido": 3, "estandar": 12, "estudio": 20}[profile]
        if len(plan.tasks) < minimum:
            raise PlanError(f"WBS insuficiente para perfil {profile}: mínimo {minimum} tareas")
    if len(parents) + len(plan.tasks) > config.max_tasks:
        raise PlanError("Demasiadas tareas")
    for t in plan.tasks:
        if not t.id or t.id in parents:
            raise PlanError(f"Identificador vacío o duplicado {t.id}")
        if t.employee not in employees:
            raise PlanError(f"Empleado inexistente {t.employee} para la tarea {t.id}")
        if t.kind not in policies or t.max_retries < 0:
            raise PlanError(f"Tipo o reintentos inválidos para {t.id}")
        try:
            gates = ordered_gates(json.loads(policies[t.kind]))
        except ToolError as exc:
            raise PlanError(f"Política inválida para {t.kind}") from exc
        if strict and "CRITIC_PASS" in gates and len(employees) < 2:
            raise PlanError("CRITIC_PASS requiere al menos dos empleados para separar autor y crítico")
        for gate in gates:
            reviewer = GATES[gate].required_employee
            if reviewer and reviewer not in employees:
                raise PlanError(f"Empleado inexistente {reviewer} para la puerta {gate}")
        try:
            Draft202012Validator.check_schema(t.schema)
        except SchemaError as exc:
            raise PlanError(
                f"Contrato inválido para {t.id} en {exc.json_path} · {exc.message}"
            ) from exc
        _validate_kind_schema(t.kind, t.schema, strict)
        parents[t.id] = t.parent
    for key, parent in parents.items():
        if parent is not None and parent not in parents:
            raise PlanError(f"Tarea padre inexistente {parent} para {key}")
    depth = {}
    for key in _order({k: [] if p is None else [p] for k, p in parents.items()}, "jerarquía"):
        depth[key] = depth.get(parents[key], 0) + 1
        if depth[key] > config.max_depth:
            raise PlanError(f"Profundidad máxima excedida en {key} (límite {config.max_depth})")

    outputs = {r["id"]: r["task_id"] for r in db.execute("SELECT id,task_id FROM deliverables")}
    graph = {k: set() for k in parents}

    def edge(task, needs, output):
        if (needs is None) == (output is None):
            raise PlanError("Cada dependencia exige una tarea o un entregable")
        if output is not None:
            if output not in outputs:
                raise PlanError("Entregable inexistente")
            needs = outputs[output]
        if task not in graph or needs not in graph:
            raise PlanError(f"Referencia a tarea inexistente en {task} -> {needs}")
        if task == needs:
            raise PlanError(f"Autorreferencia en dependencias de {task}")
        graph[task].add(needs)

    for row in db.execute("SELECT task_id,needs_task,needs_output FROM dependencies"):
        edge(*row)
    for t in existing.values():
        if t["input_id"] is not None:
            edge(t["id"], None, t["input_id"])
    for t in plan.tasks:
        if t.input_id is not None:
            edge(t.id, None, t.input_id)
    seen = set()
    for d in plan.dependencies:
        if d in seen:
            raise PlanError(f"Dependencia duplicada en {d.task}")
        seen.add(d)
        edge(d.task, d.needs_task, d.needs_output)
    order = _order({key: sorted(edges) for key, edges in graph.items()}, "dependencias")
    if strict:
        phases = {"kickoff", "mvp", "pulido", "cierre"}
        new_tasks = [t for t in plan.tasks if t.id not in existing]
        edges = [(d.task, d.needs_task) for d in plan.dependencies if d.needs_task]
        if len(new_tasks) > 2 and len(edges) >= len(new_tasks) - 1:
            # A full one-in/one-out chain has no parallel branch.
            indegree = {t.id: 0 for t in new_tasks}
            for task, need in edges:
                if task in indegree and need in indegree:
                    indegree[task] += 1
            if max(indegree.values(), default=0) <= 1:
                raise PlanError("WBS lineal: declara ramas paralelas con dependencias reales")
        milestones = {t.id for t in new_tasks if t.kind == "hito"}
        for phase in phases:
            if not any(phase in t.id.lower() or phase in t.description.lower() for t in new_tasks if t.kind == "hito"):
                raise PlanError(f"Falta un hito de fase {phase}")
    for d in plan.dependencies:
        if (
            d.task in existing
            and db.execute("SELECT 1 FROM runs WHERE task_id=?", (d.task,)).fetchone()
        ):
            raise PlanError("No se pueden cambiar dependencias de una tarea ya iniciada")
    return policies, [key for key in order if key not in existing]


def persist_plan(db, plan: Plan, config=DEFAULT_CONFIG, *, planning_id=None, dry_run=False, strict_profile=None):
    with transaction(db):
        policies, order = _validate(db, plan, config, strict_profile)
        if planning_id is not None:
            db.execute(
                """UPDATE planning_runs SET state=?,finished_at=?
                          WHERE id=? AND state='RECEIVED'""",
                ("VALIDATED" if dry_run else "COMMITTED", int(time.time()), planning_id),
            )
        if dry_run:
            return order
        db.executemany(
            "INSERT INTO departments(id,name,parent_id,active) VALUES(?,?,?,1)",
            [(d.id, d.name, d.parent) for d in plan.departments],
        )
        if dry_run:
            return order
        db.executemany(
            """INSERT INTO employees
            (id,department_id,rank,tier,model,prompt,tools_json,boss_id) VALUES(?,?,?,?,?,?,?,?)""",
            [
                (e.id, e.department, e.rank, e.tier, e.model, e.prompt, canonical(e.tools), e.boss)
                for e in plan.employees
            ],
        )
        db.execute(
            "UPDATE departments SET active=1 WHERE id IN (SELECT department_id FROM employees)"
        )
        db.executemany(
            """INSERT INTO tasks
            (id,kind,description,instructions,schema_json,gates_json,parent_id,employee_id,
             priority,max_retries,input_id,audit_existing) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    t.id,
                    t.kind,
                    t.description,
                    t.instructions,
                    canonical(t.schema),
                    policies[t.kind],
                    t.parent,
                    t.employee,
                    t.priority,
                    t.max_retries,
                    t.input_id,
                    int(t.audit_existing),
                )
                for t in plan.tasks
            ],
        )
        db.executemany(
            "INSERT INTO dependencies(task_id,needs_task,needs_output) VALUES(?,?,?)",
            [(d.task, d.needs_task, d.needs_output) for d in plan.dependencies],
        )
        return order
