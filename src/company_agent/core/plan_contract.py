"""Validar datos del proveedor antes de construir objetos del dominio."""

from jsonschema import Draft202012Validator

from .errors import PlanError
from .models import Department, Dependency, Employee, Plan, Task, canonical


def _object(properties, required):
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _array(items, limit, minimum=0):
    return {"type": "array", "items": items, "minItems": minimum, "maxItems": limit}


ID = {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$"}
PARENT = {"anyOf": [ID, {"type": "null"}]}
TEXT = {"type": "string", "minLength": 1, "maxLength": 16000}
OUTPUT = {"type": ["integer", "null"], "minimum": 1, "maximum": 2**63 - 1}
DEPARTMENT = _object(
    {"id": ID, "name": {"type": "string", "minLength": 1, "maxLength": 160}, "parent": ID},
    ["id", "name"],
)
EMPLOYEE = _object(
    {
        "id": ID,
        "department": ID,
        "rank": TEXT,
        "prompt": TEXT,
        "boss": PARENT,
        "tier": {"enum": ["basic", "mid", "high"]},
        "model": {"const": "auto"},
        "tools": {"type": "array", "maxItems": 0},
    },
    ["id", "department", "rank", "prompt", "tier"],
)
TASK = _object(
    {
        "id": ID,
        "kind": ID,
        "description": TEXT,
        "instructions": TEXT,
        "schema": {"type": "object"},
        "employee": ID,
        "parent": PARENT,
        "priority": {"type": "integer", "minimum": -1000000, "maximum": 1000000},
        "max_retries": {"type": "integer", "minimum": 0, "maximum": 10},
        "input_id": OUTPUT,
        "audit_existing": {"type": "boolean"},
    },
    ["id", "kind", "description", "instructions", "schema", "employee"],
)
DEPENDENCY = _object({"task": ID, "needs_task": PARENT, "needs_output": OUTPUT}, ["task"])
DEPENDENCY["oneOf"] = [
    {"required": ["needs_task"], "properties": {"needs_task": ID}},
    {"required": ["needs_output"], "properties": {"needs_output": {"type": "integer"}}},
]
PLAN_SCHEMA = _object(
    {
        "departments": _array(DEPARTMENT, 100),
        "employees": _array(EMPLOYEE, 200),
        "tasks": _array(TASK, 1000, 1),
        "dependencies": _array(DEPENDENCY, 5000),
    },
    ["departments", "employees", "tasks", "dependencies"],
)
VALIDATOR = Draft202012Validator(PLAN_SCHEMA)


def _check_contract(value, depth=0):
    if depth > 32:
        raise PlanError("Contrato demasiado profundo")
    if isinstance(value, dict):
        for name, part in value.items():
            if name in {"$ref", "$dynamicRef", "$recursiveRef", "pattern", "patternProperties"}:
                raise PlanError(f"El contrato generado debe ser autocontenido, sin {name}")
            _check_contract(part, depth + 1)
    elif isinstance(value, list):
        for part in value:
            _check_contract(part, depth + 1)


def decode_plan(db, payload):
    if len(canonical(payload).encode("utf-8")) > 1_000_000:
        raise PlanError("El plan supera 1 MB")
    error = next(VALIDATOR.iter_errors(payload), None)
    if error:
        path = ".".join(map(str, error.absolute_path)) or "plan"
        expected = error.validator_value
        if error.validator == "required":
            expected = [k for k in expected if k not in error.instance]
        if error.validator == "additionalProperties":
            expected = sorted(set(error.instance) - set(error.schema["properties"]))
        if error.validator == "oneOf":
            expected = "una tarea o un entregable, exclusivamente"
        raise PlanError(f"{path} incumple {error.validator} ({str(expected)[:300]})")
    employees = []
    for raw in payload["employees"]:
        values = {"boss": None if raw["id"] == "ceo" else "ceo", **raw, "tools": ()}
        employees.append(Employee(**values))
    tasks = tuple(Task(**raw) for raw in payload["tasks"])
    dependencies = tuple(Dependency(**raw) for raw in payload["dependencies"])
    task_ids = {task.id for task in tasks}
    for task in tasks:
        _check_contract(task.schema)
    if any(edge.task not in task_ids for edge in dependencies):
        raise PlanError("Solo se pueden declarar dependencias para tareas nuevas")
    for key in [t.input_id for t in tasks] + [d.needs_output for d in dependencies]:
        if (
            key is not None
            and not db.execute(
                """SELECT 1 FROM deliverables v JOIN runs r ON r.id=v.run_id
                WHERE v.id=? AND r.state='DONE'""",
                (key,),
            ).fetchone()
        ):
            raise PlanError("Referencia a entrega inexistente o sin aprobar")
    return Plan(
        tasks,
        dependencies,
        tuple(Department(**d) for d in payload["departments"]),
        tuple(employees),
    )
