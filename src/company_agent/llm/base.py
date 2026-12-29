from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Request:
    run_id: int
    model: str
    prompt: str
    kind: str
    context: dict


@dataclass(frozen=True)
class Result:
    informe_humano: str
    payload_json: object
    tipo_esquema: str
    actual_model: str
    tokens_in: int
    tokens_out: int
    cost_micro: int


class Provider(Protocol):
    def generate(self, request: Request) -> Result: ...
