from dataclasses import dataclass

from ..llm.base import Provider, Request


@dataclass(frozen=True)
class Worker:
    run_id: int
    model: str
    prompt: str
    kind: str
    provider: Provider

    def execute(self, context):
        return self.provider.generate(
            Request(self.run_id, self.model, self.prompt, self.kind, context)
        )
