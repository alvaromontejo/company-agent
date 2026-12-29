from .errors import CompanyError

TRANSITIONS = {
    "PENDING": {"RUNNING", "BLOCKED"},
    "RUNNING": {"PENDING", "IN_AUDIT", "AWAITING_BOARD", "BLOCKED"},
    "IN_AUDIT": {"REJECTED", "DONE", "AWAITING_BOARD", "BLOCKED"},
    "REJECTED": {"PENDING", "AWAITING_BOARD"},
    "AWAITING_BOARD": {"PENDING"},
    "BLOCKED": {"PENDING"},
    "DONE": set(),
}


def validate_transition(source, target):
    if target not in TRANSITIONS.get(source, ()):
        raise CompanyError(f"Transición inválida {source} -> {target}")
