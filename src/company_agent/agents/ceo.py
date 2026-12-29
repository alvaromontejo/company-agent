from ..core.models import Department, Dependency, Employee, Plan, Task

CATALOG = {
    "type": "object",
    "required": ["productos"],
    "additionalProperties": False,
    "properties": {
        "productos": {
            "type": "array",
            "minItems": 1,
            "maxItems": 5,
            "items": {
                "type": "object",
                "required": ["sku", "precio_centimos"],
                "additionalProperties": False,
                "properties": {
                    "sku": {"type": "string", "minLength": 1},
                    "precio_centimos": {"type": "integer", "minimum": 0},
                },
            },
        }
    },
}

OPTIONS = {
    "corregir": "Autorizar la corrección con el contrato vigente",
    "revisar": "Revisar los datos de origen y regenerar la entrega",
}


def pilot_plan():
    return Plan(
        departments=(
            Department("catalogo", "Catálogo interno", "producto"),
            Department("api", "Integración API", "ingenieria"),
        ),
        employees=(
            Employee("ceo", "dg", "CEO", "Coordina el piloto y valida el hito.", None, "high"),
            Employee("editor", "catalogo", "Especialista", "Normaliza precios en céntimos."),
            Employee("integrador", "api", "Ingeniero", "Configura el acceso a la API."),
            Employee("qa-bot", "qa", "Validador automático", "Comprueba contratos JSON Schema."),
        ),
        tasks=(
            Task(
                "piloto",
                "hito",
                "Crear un catálogo JSON para una mini API interna.",
                "Publica el catálogo validado tras comprobar el acceso.",
                CATALOG,
                "ceo",
            ),
            Task(
                "productos",
                "catalogo",
                "Preparar dos productos.",
                "Usa céntimos enteros y SKU únicos.",
                CATALOG,
                "editor",
                "piloto",
                20,
            ),
            Task(
                "acceso",
                "acceso",
                "Definir el acceso de la mini API.",
                "Se requiere autorización del Consejo para confirmar el ámbito.",
                {
                    "type": "object",
                    "required": ["ambito"],
                    "additionalProperties": False,
                    "properties": {"ambito": {"const": "interno"}},
                },
                "integrador",
                "piloto",
                10,
            ),
        ),
        dependencies=(Dependency("piloto", "productos"), Dependency("piloto", "acceso")),
    )


def board_case(task, reason):
    context = {
        "tarea": task["description"],
        "motivo": reason,
        "entregable": task["output_id"],
        "responsable": task["employee_id"],
        "rechazos": task["rejections"],
    }
    if task["state"] == "REJECTED":
        gate = reason.get("puerta", "Auditoría")
        issues = []
        for error in reason.get("errores", [])[:5]:
            path = ".".join(map(str, error.get("ruta", []))) or "raíz"
            issues.append(f"{gate} pide revisar {path} ({error.get('regla', 'contrato')})")
        return (
            context,
            [f"{task['employee_id']} presentó la entrega {task['output_id']}.", *issues],
            "corregir",
            {
                **OPTIONS,
                "corregir": f"Corregir los errores de {gate} en la entrega {task['output_id']} y mantener el contrato",
            },
        )
    diagnostic = reason.get("motivo") or reason.get("puerta") or reason.get("tipo", "fallo técnico")
    return (
        context,
        [f"Incidencia de {task['employee_id']} en {task['kind']}.", str(diagnostic)],
        "revisar",
        {
            "revisar": "Comprobar el servicio o la herramienta afectada y reintentar",
            "corregir": "Reintentar con la configuración corregida y el mismo contrato",
        },
    )


PLANNING_PROMPT = """Eres el CEO. Diseña un plan de trabajo para el encargo del Consejo.
Devuelve el plan como payload_json conforme al contrato. En un reintento corrige solo el error
indicado del último plan. Usa identificadores nuevos, sin duplicar departamentos o empleados.
Declara primero los superiores. Si falta ceo, créalo en dg con tier high y boss null.
Usa operativa, analisis, integracion o hito cuando proceda. El parent define jerarquía.
Una dependencia task -> needs_task significa que task espera la entrega de needs_task.
El hito final debe esperar a sus entradas. El campo schema es el JSON Schema de payload_json
de cada tarea, autocontenido, sin referencias ni expresiones regulares. Usa model auto y
tools vacío. No solicites claves ni herramientas."""


def planning_context(db, brief, config, contract):
    def rows(sql):
        return [dict(row) for row in db.execute(sql)]

    return {
        "encargo": brief,
        "departments": rows("SELECT id,name,parent_id,active FROM departments ORDER BY id"),
        "employees": rows("SELECT id,department_id,rank,tier,boss_id FROM employees ORDER BY id"),
        "kinds": [r[0] for r in db.execute("SELECT kind FROM gate_policies ORDER BY kind")],
        "tasks": rows("SELECT id,kind,state,output_id FROM tasks ORDER BY id"),
        "max_tasks": config.max_tasks,
        "max_depth": config.max_depth,
        "contrato": contract,
    }
