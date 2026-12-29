import json
import time

from ..core.errors import CompanyError
from ..db.connection import transaction
from ..db.repositories import sign, transition
from ..gates.base import Verdict


def list_open(db):
    kickoff = db.execute("SELECT stop_after_kickoff,kickoff_approved,profile FROM project_settings WHERE id=1").fetchone()
    if kickoff and kickoff[0] and not kickoff[1]:
        print(f"Kick-Off · AWAITING_BOARD · perfil {kickoff[2]} · aprobar con aprobar-kickoff")
    rows = db.execute("SELECT * FROM escalations WHERE state='OPEN' ORDER BY id").fetchall()
    if not rows and not (kickoff and kickoff[0] and not kickoff[1]):
        print("Sin escalaciones abiertas.")
    for row in rows:
        print(f"#{row['id']} · {row['task_id']} · OPEN")
        print("  Contexto", row["context_json"])
        print("  Posturas", *json.loads(row["positions_json"]), sep=" · ")
        print("  El CEO recomienda", row["recommendation"])
        for key, label in json.loads(row["options_json"]).items():
            print(f"    {key} — {label}")


def resolve(db, case_id, decision):
    now = int(time.time())
    with transaction(db):
        case = db.execute(
            "SELECT * FROM escalations WHERE id=? AND state='OPEN'", (case_id,)
        ).fetchone()
        if not case:
            raise CompanyError("Escalación inexistente o ya resuelta")
        options = json.loads(case["options_json"])
        if decision not in options:
            raise CompanyError("Opciones válidas " + ", ".join(options))
        task_id = case["task_id"]
        db.execute(
            """UPDATE escalations SET state='RESOLVED',decision=?,resolved_at=?
                      WHERE id=?""",
            (decision, now, case_id),
        )
        output = db.execute(
            "SELECT id FROM deliverables WHERE run_id=?", (case["run_id"],)
        ).fetchone()
        verdict = Verdict(
            "RESOLVED", options[decision], {"consejo": decision, "escalacion": case_id}
        )
        sign(db, case["run_id"], output[0] if output else None, "BOARD", verdict, now)
        transition(db, task_id, "PENDING")
        db.execute(
            """UPDATE tasks SET next_attempt_at=0,
                      failures=0,rejections=0 WHERE id=?""",
            (task_id,),
        )
    print(f"#{case_id} RESOLVED · {task_id} PENDING")
