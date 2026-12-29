import json

from ..core.errors import InconsistentData
from ..core.models import canonical, digest
from ..core.state_machine import validate_transition

# Una versión explícita solo es utilizable si pasó su propia auditoría.
READY = """
SELECT t.*,e.model,e.prompt,e.tier,e.tools_json,e.rank,e.department_id,
       dep.name AS department_name FROM tasks t
JOIN employees e ON e.id=t.employee_id
JOIN departments dep ON dep.id=e.department_id
WHERE t.state='PENDING' AND t.next_attempt_at<=?
  AND (t.lease_until IS NULL OR t.lease_until<=?)
  AND NOT EXISTS (
    SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.needs_task
    WHERE d.task_id=t.id AND p.state<>'DONE'
  )
  AND NOT EXISTS (
    SELECT 1 FROM (
        SELECT needs_output AS ref FROM dependencies WHERE task_id=t.id
        UNION SELECT t.input_id
    ) i LEFT JOIN deliverables v ON v.id=i.ref LEFT JOIN runs r ON r.id=v.run_id
    WHERE i.ref IS NOT NULL AND COALESCE(r.state,'')<>'DONE'
  )
ORDER BY t.priority DESC,t.id
"""


def transition(db, task_id, target):
    state = db.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
    validate_transition(state, target)
    db.execute("UPDATE tasks SET state=? WHERE id=?", (target, task_id))


def read_delivery(db, output_id):
    row = db.execute("SELECT * FROM deliverables WHERE id=?", (output_id,)).fetchone()
    if not row or digest(row["payload_json"]) != row["sha256"]:
        raise InconsistentData("Entregable ausente o con hash inválido")
    return {
        "informe_humano": row["informe_humano"],
        "payload_json": json.loads(row["payload_json"]),
        "tipo_esquema": row["tipo_esquema"],
        "sha256": row["sha256"],
    }


def effective_instructions(db, task):
    instructions = task["instructions"]
    decision = db.execute(
        """
        SELECT decision,options_json FROM escalations WHERE task_id=? AND state='RESOLVED'
        ORDER BY id DESC LIMIT 1
    """,
        (task["id"],),
    ).fetchone()
    if decision:
        key = decision["decision"]
        label = json.loads(decision["options_json"])[key]
        instructions += f"\nDecisión del Consejo ({key}) — {label}."
    return instructions


def input_ids(db, task):
    refs = db.execute(
        """
        SELECT COALESCE(d.needs_output,p.output_id) AS ref FROM dependencies d
        LEFT JOIN tasks p ON p.id=d.needs_task WHERE d.task_id=?
    """,
        (task["id"],),
    )
    ids = {row[0] for row in refs}
    if task["input_id"] is not None:
        ids.add(task["input_id"])
    return sorted(ids, key=lambda value: value or 0)


def snapshot(db, task):
    return {
        "tier": task["tier"],
        "rank": task["rank"],
        "department_id": task["department_id"],
        "department_name": task["department_name"],
        "tools": json.loads(task["tools_json"]),
        "gates": json.loads(task["gates_json"]),
        "kind": task["kind"],
        "prompt": task["prompt"],
        "schema_json": json.loads(task["schema_json"]),
        "description": task["description"],
        "instructions": effective_instructions(db, task),
        "input_ids": input_ids(db, task),
        "model_setting": task["model"],
    }


def context(db, task, config=None):
    result = {
        "descripcion": task["description"],
        "instrucciones": config["instructions"] if config else effective_instructions(db, task),
        "contrato": json.loads(task["schema_json"]),
    }
    rejected = db.execute(
        """
        SELECT r.id, v.id AS output, s.errores_json FROM runs r
        LEFT JOIN deliverables v ON v.run_id=r.id AND v.task_id=r.task_id
        LEFT JOIN signatures s ON s.run_id=r.id AND s.deliverable_id=v.id AND s.verdict='REJECTED'
        WHERE r.task_id=? AND r.state='REJECTED' ORDER BY r.id DESC,s.id DESC LIMIT 1
    """,
        (task["id"],),
    ).fetchone()
    if task["retry_from_id"] is not None or task["rejections"]:
        if (
            not rejected
            or rejected["output"] is None
            or task["output_id"] is None
            or rejected["output"] != task["retry_from_id"]
            or not rejected["errores_json"]
            or not json.loads(rejected["errores_json"])
        ):
            raise InconsistentData("Falta el último entregable rechazado o su firma")
        result["ultimo_rechazado"] = read_delivery(db, rejected["output"])
        result["errores_json"] = json.loads(rejected["errores_json"])
    else:
        ids = config["input_ids"] if config else input_ids(db, task)
        if None in ids:
            raise InconsistentData("Falta la salida de una dependencia completada")
        result["inputs"] = [read_delivery(db, key) for key in ids]
    return result


def save_delivery(db, task_id, run_id, result, payload, now):
    output_id = db.execute(
        """
        INSERT INTO deliverables(task_id,run_id,version,informe_humano,payload_json,
                                 tipo_esquema,sha256,created_at)
        SELECT ?,?,COALESCE(MAX(version),0)+1,?,?,?,?,? FROM deliverables WHERE task_id=?
    """,
        (
            task_id,
            run_id,
            result.informe_humano,
            payload,
            result.tipo_esquema,
            digest(payload),
            now,
            task_id,
        ),
    ).lastrowid
    db.execute("UPDATE tasks SET output_id=?,failures=0 WHERE id=?", (output_id, task_id))
    db.execute(
        "UPDATE runs SET state='IN_AUDIT',actual_model=? WHERE id=?", (result.actual_model, run_id)
    )
    transition(db, task_id, "IN_AUDIT")


def sign(db, run_id, output_id, name, result, now):
    signer = result.signed_by_employee_id
    author = db.execute("SELECT employee_id FROM runs WHERE id=?", (run_id,)).fetchone()[0]
    if name in {"QA_PASS", "CRITIC_PASS", "CEO_OK"} and signer == author:
        raise InconsistentData(f"Separación de funciones: {name} no puede firmar la entrega de su autor")
    department = rank = department_name = None
    if signer:
        employee = db.execute(
            """SELECT e.department_id,e.rank,d.name FROM employees e
            JOIN departments d ON d.id=e.department_id WHERE e.id=?""",
            (signer,),
        ).fetchone()
        if not employee:
            raise InconsistentData(f"Firmante inexistente {signer}")
        department, rank, department_name = employee
        if name == "AUTHOR":
            config = json.loads(
                db.execute("SELECT config_json FROM runs WHERE id=?", (run_id,)).fetchone()[0]
            )
            if "rank" in config:
                department, rank, department_name = (
                    config["department_id"],
                    config["rank"],
                    config["department_name"],
                )
    elif name == "QA_PASS" and result.verdict in ("APPROVED", "REJECTED"):
        signer, department, rank, department_name = db.execute("""
            SELECT e.id,d.id,COALESCE(e.rank,'Validador automático'),d.name
            FROM departments d LEFT JOIN employees e ON e.department_id=d.id AND e.id='qa-bot'
            WHERE d.id='qa'
        """).fetchone()
    elif name == "BOARD":
        rank = "Consejo humano"
    db.execute(
        """INSERT INTO signatures
        (run_id,deliverable_id,gate,verdict,notes,errores_json,evidence_json,created_at,
         signed_by_employee_id,signed_department_id,signed_rank,signed_department_name)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id,
            output_id,
            name,
            result.verdict,
            result.notes,
            canonical(result.errors),
            canonical(result.evidence),
            now,
            signer,
            department,
            rank,
            department_name,
        ),
    )


def close_run(db, task_id, run_id, state, now, error=None):
    db.execute("UPDATE tasks SET lease_owner=NULL,lease_until=NULL WHERE id=?", (task_id,))
    db.execute(
        "UPDATE runs SET state=?,finished_at=?,error_json=? WHERE id=?",
        (state, now, canonical(error) if error else None, run_id),
    )


def open_case(db, task_id, run_id, case, now):
    context_data, positions, recommendation, options = case
    db.execute(
        """INSERT INTO escalations(task_id,run_id,context_json,positions_json,
                  recommendation,options_json,opened_at) VALUES(?,?,?,?,?,?,?)""",
        (
            task_id,
            run_id,
            canonical(context_data),
            canonical(positions),
            recommendation,
            canonical(options),
            now,
        ),
    )
    transition(db, task_id, "AWAITING_BOARD")


def protect_host_history(db):
    """También cubre bases v3 existentes, sin escribir durante una importación."""
    host_run = "OLD.requested_model='codex-host'"
    linked = "EXISTS (SELECT 1 FROM runs WHERE id=OLD.run_id AND requested_model='codex-host')"
    for table in ("runs", "deliverables", "signatures", "ledger", "escalations"):
        for event in ("UPDATE", "DELETE"):
            condition = host_run if table == "runs" else linked
            if table == "escalations" and event == "UPDATE":
                condition += " AND OLD.state='RESOLVED'"
            if table == "runs" and event == "UPDATE":
                condition += """ AND (OLD.finished_at IS NOT NULL OR NEW.id IS NOT OLD.id
                    OR NEW.config_json IS NOT OLD.config_json OR NEW.task_id IS NOT OLD.task_id
                    OR NEW.employee_id IS NOT OLD.employee_id OR NEW.started_at IS NOT OLD.started_at
                    OR NEW.requested_model IS NOT OLD.requested_model)"""
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS host_{table}_{event}
                BEFORE {event} ON {table} WHEN {condition}
                BEGIN SELECT RAISE(ABORT,'Historial codex-host inmutable'); END""")
