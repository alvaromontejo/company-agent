import hashlib
import json
from dataclasses import dataclass


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(payload_json):
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Department:
    id: str
    name: str
    parent: str = "dg"


@dataclass(frozen=True)
class Employee:
    id: str
    department: str
    rank: str
    prompt: str
    boss: str | None = "ceo"
    tier: str = "basic"
    model: str = "auto"
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class Task:
    id: str
    kind: str
    description: str
    instructions: str
    schema: dict
    employee: str
    parent: str | None = None
    priority: int = 0
    max_retries: int = 1
    input_id: int | None = None
    audit_existing: bool = False


@dataclass(frozen=True)
class Dependency:
    task: str
    needs_task: str | None = None
    needs_output: int | None = None


@dataclass(frozen=True)
class Plan:
    tasks: tuple[Task, ...]
    dependencies: tuple[Dependency, ...] = ()
    departments: tuple[Department, ...] = ()
    employees: tuple[Employee, ...] = ()
