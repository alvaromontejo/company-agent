from datetime import UTC, datetime

from .errors import BudgetExhausted


def available(db, now):
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    limits = db.execute("SELECT * FROM budget WHERE id=1").fetchone()
    total, today = db.execute(
        """
        SELECT COALESCE(SUM(amount),0), COALESCE(SUM(CASE WHEN day=? THEN amount END),0)
        FROM (SELECT day, COALESCE(cost_micro, estimate_micro) amount
              FROM ledger WHERE state <> 'RELEASED')
    """,
        (day,),
    ).fetchone()
    return day, limits["global_micro"] - total, limits["daily_micro"] - today


def check(estimate, remaining):
    _, total, today = remaining
    if estimate > total:
        raise BudgetExhausted("Tope global alcanzado")
    if estimate > today:
        raise BudgetExhausted("Tope diario alcanzado")


def reserve(db, run_id, estimate, remaining, *, planning=False):
    """Se ejecuta dentro de la misma transacción que el claim."""
    check(estimate, remaining)
    day = remaining[0]
    db.execute(
        """INSERT INTO ledger(run_id,planning_id,day,state,estimate_micro)
                  VALUES(?,?,?,'RESERVED',?)""",
        (None if planning else run_id, run_id if planning else None, day, estimate),
    )


def settle(db, run_id, result, *, planning=False):
    db.execute(
        """UPDATE ledger SET state='SETTLED',cost_micro=?,tokens_in=?,tokens_out=?
                  WHERE (run_id=? OR planning_id=?) AND state='RESERVED'""",
        (
            result.cost_micro,
            result.tokens_in,
            result.tokens_out,
            None if planning else run_id,
            run_id if planning else None,
        ),
    )


def recover_planning(db, now):
    db.execute(
        """UPDATE ledger SET state='UNCERTAIN' WHERE state='RESERVED' AND planning_id IN
                  (SELECT id FROM planning_runs WHERE state='RUNNING' AND lease_until<=?)""",
        (now,),
    )
    db.execute(
        """UPDATE planning_runs SET state='INTERRUPTED',finished_at=?
                  WHERE state IN ('RUNNING','RECEIVED') AND lease_until<=?""",
        (now, now),
    )
