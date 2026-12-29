from datetime import UTC, datetime


def signature_log(db):
    print("Expediente de firmas")
    if db.execute("""SELECT 1 FROM signatures WHERE signed_rank IS NULL
                   AND verdict IN ('APPROVED','REJECTED') AND gate IN ('AUTHOR','CEO_OK')
                   LIMIT 1""").fetchone():
        print("Las firmas históricas sin puesto o departamento se muestran con un guion.")
    print(
        "Fecha UTC | Ejecución | Tarea / versión | Puerta | Veredicto | Firmante | Departamento | Puesto | Notas"
    )
    for row in db.execute("""
        SELECT s.*,r.task_id,v.version FROM signatures s JOIN runs r ON r.id=s.run_id
        LEFT JOIN deliverables v ON v.id=s.deliverable_id ORDER BY s.created_at,s.id
    """):
        actor = row["signed_by_employee_id"]
        if not actor:
            if row["gate"] == "BOARD":
                actor = "Consejo"
            elif row["verdict"] in ("ERROR", "SKIPPED"):
                actor = "Sin firma"
            else:
                actor = "Sistema" if row["gate"] == "QA_PASS" else "Desconocido"
        timestamp = datetime.fromtimestamp(row["created_at"], UTC).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{timestamp} | #{row['run_id']} | {row['task_id']} v{row['version'] or '-'} | "
            f"{row['gate']} | {row['verdict']} | {actor} | "
            f"{row['signed_department_name'] or '-'} | {row['signed_rank'] or '-'} | {row['notes']}"
        )


def report(db):
    print("Informe matutino · acumulado del proyecto")
    closed = db.execute(
        "SELECT id FROM tasks WHERE state='DONE' ORDER BY completed_at,id"
    ).fetchall()
    print(f"Tareas cerradas ({len(closed)})", ", ".join(r[0] for r in closed))
    print("Rechazos por puerta")
    for gate, count in db.execute("""SELECT gate,COUNT(*) FROM signatures
                                    WHERE verdict='REJECTED' GROUP BY gate ORDER BY gate"""):
        print(f"  {gate} · {count}")
    print("Escalaciones abiertas")
    for case, task in db.execute("SELECT id,task_id FROM escalations WHERE state='OPEN'"):
        print(f"  #{case} · {task}")
    print("Departamento | Modelo | Tokens entrada/salida | Coste | Reservado | Incierto (micro)")
    for dep, model, input_n, output_n, cost, reserved, uncertain in db.execute("""
        SELECT COALESCE(json_extract(r.config_json,'$.department_name'),d.name,'Dirección General (planificación)') AS department,
               COALESCE(r.actual_model,r.requested_model,p.actual_model,p.requested_model) AS model,
               SUM(l.tokens_in),SUM(l.tokens_out),COALESCE(SUM(l.cost_micro),0),
               SUM(CASE WHEN l.state='RESERVED' THEN l.estimate_micro ELSE 0 END),
               SUM(CASE WHEN l.state='UNCERTAIN' THEN l.estimate_micro ELSE 0 END)
        FROM ledger l LEFT JOIN runs r ON r.id=l.run_id LEFT JOIN employees e ON e.id=r.employee_id
        LEFT JOIN departments d ON d.id=e.department_id
        LEFT JOIN planning_runs p ON p.id=l.planning_id
        GROUP BY 1,2 ORDER BY 1,2
    """):
        print(f"{dep} | {model} | {input_n}/{output_n} | {cost} | {reserved} | {uncertain}")
    signature_log(db)


def write_report(db):
    settings = db.execute("SELECT profile,specification_json FROM project_settings WHERE id=1").fetchone()
    planning = [dict(r) for r in db.execute("SELECT * FROM planning_runs ORDER BY id")]
    tasks = [dict(r) for r in db.execute("SELECT t.id,t.kind,t.employee_id,t.state,t.completed_at,d.name AS department FROM tasks t JOIN employees e ON e.id=t.employee_id JOIN departments d ON d.id=e.department_id ORDER BY t.completed_at,t.id")]
    artifacts = [dict(r) for r in db.execute("SELECT a.*,v.task_id,v.version,r.started_at FROM deliverable_artifacts a JOIN deliverables v ON v.id=a.deliverable_id JOIN runs r ON r.id=v.run_id ORDER BY a.id")]
    reviews = [dict(r) for r in db.execute("SELECT * FROM quality_reviews ORDER BY deliverable_id,round_number")]
    signatures = [dict(r) for r in db.execute("SELECT gate,verdict,notes,signed_by_employee_id FROM signatures ORDER BY id")]
    versions = {}
    for row in db.execute("SELECT task_id,version,payload_json FROM deliverables ORDER BY task_id,version"):
        versions.setdefault(row[0], []).append({"version": row[1], "payload": json.loads(row[2])})
    comparison = {key: {"v1": values[0]["payload"], "final": values[-1]["payload"], "changed": values[0]["payload"] != values[-1]["payload"]} for key, values in versions.items()}
    data_spec = json.loads(settings[1]) if settings and settings[1] else None
    data = {
        "profile": settings[0] if settings else None,
        "specification": json.loads(settings[1]) if settings and settings[1] else None,
        "planning_runs": planning,
        "tasks": tasks,
        "artifacts": artifacts,
        "quality_reviews": reviews,
        "signatures": signatures,
        "signatures_reales": sum(1 for s in signatures if s["signed_by_employee_id"] and "SIMULADO" not in s["notes"]),
        "signatures_simuladas": sum(1 for s in signatures if "SIMULADO" in s["notes"]),
        "versions": versions,
        "version_comparison": comparison,
        "planning_summary": {"planning_runs": len(planning), "requisitos_propuestos": data_spec.get("requisitos_propuestos", []) if data_spec else [], "tareas_entregadas": [task["id"] for task in tasks if task["state"] == "DONE"]},
        "open_escalations": [dict(r) for r in db.execute("SELECT id,task_id,context_json FROM escalations WHERE state='OPEN'")],
        "rejections": [dict(r) for r in db.execute("SELECT gate,COUNT(*) AS count FROM signatures WHERE verdict='REJECTED' GROUP BY gate")],
    }
    lines = ["# Informe auditable company-agent", "", f"Perfil: {data['profile']}", "", f"Planning runs: {len(planning)}", "", "## Cronología de entregas"]
    for task in tasks:
        line = f"- {task['id']} ({task['kind']}) · {task['department']} / {task['employee_id']} · {task['state']}"
        entries = [a for a in artifacts if a["task_id"] == task["id"]]
        if entries:
            line += " · " + ", ".join(f"{a['relative_path']} {a['origin']} sha256={a['sha256']}" for a in entries)
        lines.append(line)
    lines.extend(["", "## Rondas CRITIC_PASS"])
    for review in reviews:
        lines.append(f"- deliverable {review['deliverable_id']} ronda {review['round_number']}: {review['verdict']} · {review['scores_json']} · issues {review['issues_json']}")
    lines.extend(["", f"Firmas reales: {data['signatures_reales']} · simuladas: {data['signatures_simuladas']}", f"Escalaciones abiertas: {len(data['open_escalations'])}", "", "## Versiones v1 vs final"])
    for task_id, versions_for_task in versions.items():
        lines.append(f"- {task_id}: v1 → v{versions_for_task[-1]['version']} · cambios={comparison[task_id]['changed']}")
    return data, "\n".join(lines) + "\n"
