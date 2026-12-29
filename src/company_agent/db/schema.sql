PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS departments (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT UNIQUE NOT NULL,
    parent_id TEXT REFERENCES departments,
    active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1)),
    CHECK(parent_id <> id)
);

CREATE TABLE IF NOT EXISTS employees (
    id TEXT PRIMARY KEY NOT NULL,
    department_id TEXT NOT NULL REFERENCES departments,
    rank TEXT NOT NULL,
    tier TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt TEXT NOT NULL,
    tools_json TEXT NOT NULL CHECK(json_valid(tools_json) AND json_type(tools_json)='array'),
    boss_id TEXT REFERENCES employees,
    CHECK(boss_id <> id)
);

CREATE TABLE IF NOT EXISTS gate_policies (
    kind TEXT PRIMARY KEY NOT NULL,
    gates_json TEXT NOT NULL CHECK(json_valid(gates_json) AND json_type(gates_json)='array'
                                  AND json_array_length(gates_json)>0)
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    description TEXT NOT NULL,
    instructions TEXT NOT NULL,
    schema_json TEXT NOT NULL CHECK(json_valid(schema_json)),
    gates_json TEXT NOT NULL CHECK(json_valid(gates_json) AND json_type(gates_json)='array'),
    parent_id TEXT REFERENCES tasks DEFERRABLE INITIALLY DEFERRED,
    employee_id TEXT NOT NULL REFERENCES employees,
    priority INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'PENDING' CHECK(state IN
        ('PENDING','RUNNING','IN_AUDIT','REJECTED','DONE','AWAITING_BOARD','BLOCKED')),
    max_retries INTEGER NOT NULL CHECK(max_retries >= 0),
    rejections INTEGER NOT NULL DEFAULT 0 CHECK(rejections >= 0),
    failures INTEGER NOT NULL DEFAULT 0 CHECK(failures >= 0),
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    input_id INTEGER REFERENCES deliverables,
    output_id INTEGER REFERENCES deliverables,
    retry_from_id INTEGER REFERENCES deliverables,
    lease_owner TEXT,
    lease_until INTEGER,
    completed_at INTEGER,
    CHECK(id <> parent_id),
    CHECK((lease_owner IS NULL) = (lease_until IS NULL))
);
CREATE INDEX IF NOT EXISTS ready ON tasks(state, next_attempt_at, priority DESC);
CREATE INDEX IF NOT EXISTS leases ON tasks(state, lease_until);

CREATE TABLE IF NOT EXISTS dependencies (
    task_id TEXT NOT NULL REFERENCES tasks,
    needs_task TEXT REFERENCES tasks,
    needs_output INTEGER REFERENCES deliverables,
    CHECK((needs_task IS NULL) <> (needs_output IS NULL)),
    CHECK(task_id <> needs_task),
    UNIQUE(task_id, needs_task),
    UNIQUE(task_id, needs_output)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks,
    employee_id TEXT NOT NULL REFERENCES employees,
    state TEXT NOT NULL CHECK(state IN
        ('RUNNING','IN_AUDIT','DONE','REJECTED','PROVIDER_ERROR','TOOL_ERROR',
         'DATA_ERROR','INTERRUPTED')),
    requested_model TEXT NOT NULL,
    actual_model TEXT,
    config_json TEXT NOT NULL CHECK(json_valid(config_json)),
    error_json TEXT CHECK(json_valid(error_json)),
    started_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS live_run ON runs(task_id) WHERE finished_at IS NULL;
CREATE INDEX IF NOT EXISTS attempts ON runs(task_id,id);

CREATE TABLE IF NOT EXISTS deliverables (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks,
    run_id INTEGER UNIQUE NOT NULL REFERENCES runs,
    version INTEGER NOT NULL CHECK(version > 0),
    informe_humano TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    tipo_esquema TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    created_at INTEGER NOT NULL,
    UNIQUE(task_id, version)
);

CREATE TABLE IF NOT EXISTS escalations (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks,
    run_id INTEGER NOT NULL UNIQUE REFERENCES runs,
    state TEXT NOT NULL DEFAULT 'OPEN' CHECK(state IN ('OPEN','RESOLVED')),
    context_json TEXT NOT NULL CHECK(json_valid(context_json)),
    positions_json TEXT NOT NULL CHECK(json_valid(positions_json)),
    recommendation TEXT NOT NULL,
    options_json TEXT NOT NULL CHECK(json_valid(options_json)),
    decision TEXT,
    opened_at INTEGER NOT NULL,
    resolved_at INTEGER,
    CHECK((state='RESOLVED') = (decision IS NOT NULL AND resolved_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS pending_board ON escalations(task_id) WHERE state='OPEN';

CREATE TABLE IF NOT EXISTS signatures (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs,
    deliverable_id INTEGER REFERENCES deliverables,
    gate TEXT NOT NULL,
    signed_by_employee_id TEXT REFERENCES employees,
    signed_department_id TEXT REFERENCES departments,
    signed_rank TEXT,
    signed_department_name TEXT,
    verdict TEXT NOT NULL CHECK(verdict IN ('APPROVED','REJECTED','SKIPPED','RESOLVED','ERROR')),
    notes TEXT NOT NULL,
    errores_json TEXT NOT NULL CHECK(json_valid(errores_json)),
    evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
    created_at INTEGER NOT NULL,
    UNIQUE(run_id,gate),
    CHECK(deliverable_id IS NOT NULL OR gate='BOARD')
);
CREATE INDEX IF NOT EXISTS audit_history ON signatures(deliverable_id,verdict);

CREATE TABLE IF NOT EXISTS unblock_events (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks,
    reason TEXT NOT NULL CHECK(length(trim(reason))>0),
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS budget (
    id INTEGER PRIMARY KEY CHECK(id=1),
    global_micro INTEGER NOT NULL CHECK(global_micro>=0),
    daily_micro INTEGER NOT NULL CHECK(daily_micro>=0)
);
CREATE TABLE IF NOT EXISTS planning_runs (
    id INTEGER PRIMARY KEY,
    attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3),
    dry_run INTEGER NOT NULL CHECK(dry_run IN (0,1)),
    brief_sha256 TEXT NOT NULL CHECK(length(brief_sha256)=64),
    requested_model TEXT NOT NULL,
    actual_model TEXT,
    state TEXT NOT NULL CHECK(state IN ('RUNNING','RECEIVED','REJECTED','VALIDATED',
                                       'COMMITTED','PROVIDER_ERROR','INTERRUPTED')),
    error_json TEXT CHECK(json_valid(error_json)),
    started_at INTEGER NOT NULL,
    lease_until INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY,
    run_id INTEGER UNIQUE REFERENCES runs,
    planning_id INTEGER UNIQUE REFERENCES planning_runs,
    day TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('RESERVED','SETTLED','RELEASED','UNCERTAIN')),
    estimate_micro INTEGER NOT NULL CHECK(estimate_micro >= 0),
    cost_micro INTEGER CHECK(cost_micro >= 0),
    tokens_in INTEGER NOT NULL DEFAULT 0 CHECK(tokens_in >= 0),
    tokens_out INTEGER NOT NULL DEFAULT 0 CHECK(tokens_out >= 0),
    CHECK((run_id IS NULL) <> (planning_id IS NULL)),
    CHECK((state='SETTLED') = (cost_micro IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS daily_cost ON ledger(day,state);

CREATE TABLE IF NOT EXISTS project_settings (
    id INTEGER PRIMARY KEY CHECK(id=1),
    profile TEXT NOT NULL DEFAULT 'rapido' CHECK(profile IN ('rapido','estandar','estudio')),
    strict_kickoff INTEGER NOT NULL DEFAULT 0 CHECK(strict_kickoff IN (0,1)),
    stop_after_kickoff INTEGER NOT NULL DEFAULT 0 CHECK(stop_after_kickoff IN (0,1)),
    kickoff_approved INTEGER NOT NULL DEFAULT 0 CHECK(kickoff_approved IN (0,1)),
    closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN (0,1)),
    min_tasks INTEGER NOT NULL DEFAULT 20 CHECK(min_tasks>=1),
    min_polish_rounds INTEGER NOT NULL DEFAULT 0 CHECK(min_polish_rounds>=0),
    min_issues_found INTEGER NOT NULL DEFAULT 5 CHECK(min_issues_found>=0),
    min_score INTEGER NOT NULL DEFAULT 8 CHECK(min_score BETWEEN 1 AND 10),
    max_polish_rounds INTEGER NOT NULL DEFAULT 4 CHECK(max_polish_rounds>=1),
    specification_json TEXT CHECK(specification_json IS NULL OR json_valid(specification_json))
);
CREATE TABLE IF NOT EXISTS deliverable_artifacts (
    id INTEGER PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables,
    relative_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    mtime INTEGER NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('PRODUCIDO','IMPORTED')),
    UNIQUE(deliverable_id,relative_path)
);
CREATE TABLE IF NOT EXISTS quality_reviews (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables,
    round_number INTEGER NOT NULL CHECK(round_number>=1),
    reviewer_employee_id TEXT REFERENCES employees,
    scores_json TEXT NOT NULL CHECK(json_valid(scores_json)),
    issues_json TEXT NOT NULL CHECK(json_valid(issues_json)),
    verdict TEXT NOT NULL CHECK(verdict IN ('APPROVED','REJECTED')),
    created_at INTEGER NOT NULL,
    UNIQUE(deliverable_id,round_number)
);
CREATE TABLE IF NOT EXISTS execution_metrics (
    run_id INTEGER PRIMARY KEY REFERENCES runs,
    billing_mode TEXT NOT NULL CHECK(billing_mode IN ('api','host','mock')),
    duration_s REAL NOT NULL DEFAULT 0 CHECK(duration_s>=0),
    estimated_tokens INTEGER CHECK(estimated_tokens IS NULL OR estimated_tokens>=0)
);
