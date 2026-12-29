import time

from ..core.errors import CompanyError, InconsistentData
from ..db.connection import transaction
from ..db.repositories import context, read_delivery, transition


def list_blocked(db):
    rows = db.execute("""
        SELECT t.id,t.description,t.output_id,t.retry_from_id,r.id AS run_id,r.error_json
        FROM tasks t LEFT JOIN runs r ON r.id=(SELECT MAX(id) FROM runs WHERE task_id=t.id)
        WHERE t.state='BLOCKED' ORDER BY t.id
    """).fetchall()
    if not rows:
        print("Sin tareas bloqueadas.")
    for row in rows:
        print(f"{row['id']} · {row['description']} · ejecución #{row['run_id']}")
        print(f"  Salida {row['output_id']} · Rechazo {row['retry_from_id']} · {row['error_json']}")


def unblock(db, task_id, reason):
    if not reason.strip():
        raise CompanyError("Indica el motivo del desbloqueo")
    with transaction(db):
        task = db.execute(
            "SELECT * FROM tasks WHERE id=? AND state='BLOCKED'", (task_id,)
        ).fetchone()
        if not task:
            raise CompanyError("Tarea inexistente o sin bloqueo")
        # Recuperar enlaces rotos solo si se conserva el rechazo original verificable.
        last = db.execute(
            """
            SELECT r.state,v.id AS output FROM runs r
            LEFT JOIN deliverables v ON v.run_id=r.id AND v.task_id=r.task_id
            WHERE r.task_id=? AND r.state IN ('REJECTED','DONE','TOOL_ERROR')
            ORDER BY r.id DESC LIMIT 1
        """,
            (task_id,),
        ).fetchone()
        if last and last["state"] == "REJECTED":
            read_delivery(db, last["output"])
            db.execute(
                "UPDATE tasks SET output_id=?,retry_from_id=? WHERE id=?",
                (last["output"], last["output"], task_id),
            )
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        context(db, task)
        if db.execute(
            "SELECT 1 FROM runs WHERE task_id=? AND finished_at IS NULL", (task_id,)
        ).fetchone():
            raise InconsistentData("La tarea aún tiene una ejecución abierta")
        transition(db, task_id, "PENDING")
        db.execute(
            "UPDATE tasks SET next_attempt_at=0,lease_owner=NULL,lease_until=NULL WHERE id=?",
            (task_id,),
        )
        db.execute(
            "INSERT INTO unblock_events(task_id,reason,created_at) VALUES(?,?,?)",
            (task_id, reason.strip(), int(time.time())),
        )
    print(f"{task_id} · BLOCKED -> PENDING")
