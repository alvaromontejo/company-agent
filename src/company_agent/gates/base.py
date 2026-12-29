from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Review:
    task: dict
    delivery: dict
    actual_model: str
    inputs: tuple[dict, ...] = ()


@dataclass(frozen=True)
class Verdict:
    verdict: str
    notes: str
    evidence: dict
    errors: list = field(default_factory=list)
    signed_by_employee_id: str | None = None


@dataclass(frozen=True)
class Gate:
    check: Callable[[Review], Verdict]
    deterministic: bool
    required_employee: str | None = None

    def __call__(self, review: Review) -> Verdict:
        return self.check(review)
