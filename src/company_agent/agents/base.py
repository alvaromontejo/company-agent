from typing import Protocol

from ..llm.base import Result


class Agent(Protocol):
    def execute(self, context: dict) -> Result: ...
