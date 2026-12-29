import sqlite3
from contextlib import contextmanager
from importlib.resources import files

from ..config import DEFAULT_CONFIG
from ..core.models import canonical

BASE = [
    ("dg", "Dirección General", None),
    ("producto", "Producto y Estrategia", "dg"),
    ("ingenieria", "Ingeniería/Backend & Datos", "dg"),
    ("qa", "QA y Pruebas", "dg"),
    ("seguridad", "Seguridad", "dg"),
    ("legal", "Legal y Compliance", "dg"),
    ("rrhh", "RRHH", "dg"),
]


def connect(path, *, migrate=True):
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA recursive_triggers=ON")
    if migrate and db.execute("PRAGMA user_version").fetchone()[0] in (2, 3):
        try:
            initialize(db)
        except BaseException:
            db.close()
            raise
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _upgrade_signatures(db):
    columns = {r["name"] for r in db.execute("PRAGMA table_info(signatures)")}
    if "signed_by_employee_id" in columns:
        return
    db.execute("ALTER TABLE signatures ADD COLUMN signed_by_employee_id TEXT REFERENCES employees")
    db.execute("ALTER TABLE signatures ADD COLUMN signed_department_id TEXT REFERENCES departments")
    db.execute("ALTER TABLE signatures ADD COLUMN signed_rank TEXT")
    db.execute("ALTER TABLE signatures ADD COLUMN signed_department_name TEXT")
    # Solo se recuperan identidades documentadas. El puesto de entonces es desconocido.
    db.execute("""
        UPDATE signatures SET signed_by_employee_id=(
            SELECT e.id FROM employees e WHERE e.id=CASE gate
                WHEN 'AUTHOR' THEN (SELECT employee_id FROM runs WHERE id=signatures.run_id)
                WHEN 'CEO_OK' THEN json_extract(signatures.evidence_json,'$.revisor') END
        ) WHERE verdict IN ('APPROVED','REJECTED')
    """)


def initialize(db, config=DEFAULT_CONFIG):
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA user_version").fetchone()[0] > 4:
        raise ValueError("La base requiere una versión posterior de Company Agent")
    schema = files(__package__).joinpath("schema.sql").read_text(encoding="utf-8")
    columns = {r["name"] for r in db.execute("PRAGMA table_info(ledger)")}
    migrate = columns and "planning_id" not in columns
    before = (
        "DROP INDEX IF EXISTS daily_cost; ALTER TABLE ledger RENAME TO ledger_v2;"
        if migrate
        else ""
    )
    # executescript hace un commit previo. Abrir la transacción dentro del script
    # permite revertir a la vez el DDL, la copia del ledger y las semillas.
    try:
        db.executescript("BEGIN IMMEDIATE;" + before + schema)
        if migrate:
            db.execute("""INSERT INTO ledger(run_id,day,state,estimate_micro,cost_micro,tokens_in,tokens_out)
                          SELECT run_id,day,state,estimate_micro,cost_micro,tokens_in,tokens_out FROM ledger_v2""")
            db.execute("DROP TABLE ledger_v2")
        _upgrade_signatures(db)
        db.execute(
            "CREATE INDEX IF NOT EXISTS by_signer ON signatures(signed_by_employee_id,created_at)"
        )
        db.executemany(
            "INSERT OR IGNORE INTO gate_policies(kind,gates_json) VALUES(?,?)",
            [
                ("catalogo", canonical(["AUTHOR", "QA_PASS"])),
                ("acceso", canonical(["AUTHOR", "QA_PASS"])),
                ("operativa", canonical(["AUTHOR", "QA_PASS"])),
                ("analisis", canonical(["AUTHOR", "QA_PASS"])),
                ("integracion", canonical(["AUTHOR", "QA_PASS"])),
                ("hito", canonical(["AUTHOR", "QA_PASS", "CRITIC_PASS", "CEO_OK"])),
            ],
        )
        db.execute("UPDATE gate_policies SET gates_json=? WHERE kind='integracion' AND gates_json='[\"AUTHOR\",\"QA_PASS\"]'", (canonical(["AUTHOR", "QA_PASS", "CRITIC_PASS"]),))
        db.execute("UPDATE gate_policies SET gates_json=? WHERE kind='hito' AND gates_json='[\"AUTHOR\",\"QA_PASS\",\"CEO_OK\"]'", (canonical(["AUTHOR", "QA_PASS", "CRITIC_PASS", "CEO_OK"]),))
        db.executemany("INSERT OR IGNORE INTO departments(id,name,parent_id) VALUES(?,?,?)", BASE)
        db.execute(
            "INSERT OR IGNORE INTO budget VALUES(1,?,?)", (config.global_micro, config.daily_micro)
        )
        task_columns = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
        if "audit_existing" not in task_columns:
            db.execute("ALTER TABLE tasks ADD COLUMN audit_existing INTEGER NOT NULL DEFAULT 0 CHECK(audit_existing IN (0,1))")
        db.execute("INSERT OR IGNORE INTO project_settings(id,profile,strict_kickoff) VALUES(1,'rapido',0)")
        setting_columns = {r[1] for r in db.execute("PRAGMA table_info(project_settings)")}
        for field, declaration in (("closed", "INTEGER NOT NULL DEFAULT 0"), ("min_tasks", "INTEGER NOT NULL DEFAULT 20"), ("min_polish_rounds", "INTEGER NOT NULL DEFAULT 0"), ("min_issues_found", "INTEGER NOT NULL DEFAULT 5"), ("min_score", "INTEGER NOT NULL DEFAULT 8"), ("max_polish_rounds", "INTEGER NOT NULL DEFAULT 4")):
            if field not in setting_columns:
                db.execute(f"ALTER TABLE project_settings ADD COLUMN {field} {declaration}")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Se detectaron claves foráneas inválidas en la migración")
        db.execute("PRAGMA user_version=4")
        db.commit()
    except BaseException:
        db.rollback()
        raise
