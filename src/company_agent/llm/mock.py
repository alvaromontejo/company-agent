from copy import deepcopy

from jsonschema import Draft202012Validator
from referencing import Registry

from ..core.errors import ProviderError
from ..core.models import canonical, digest
from .base import Request, Result


def _mock_plan(ctx):
    if "ultimo_plan_rechazado" in ctx:
        return ctx["ultimo_plan_rechazado"]
    brief = ctx["encargo"]
    tag = digest(brief + str(len(ctx["tasks"])))[:8]
    employees = []
    if not any(e["id"] == "ceo" for e in ctx["employees"]):
        employees.append(
            {
                "id": "ceo",
                "department": "dg",
                "rank": "CEO",
                "prompt": "Revisa y consolida resultados.",
                "boss": None,
                "tier": "high",
            }
        )
    analyst = "analista-" + tag
    employees.append(
        {
            "id": analyst,
            "department": "producto",
            "rank": "Analista",
            "prompt": "Redacta el análisis del encargo.",
            "tier": "mid",
            "boss": "ceo",
        }
    )
    contract = {
        "type": "object",
        "properties": {"resultado": {"type": "string"}},
        "required": ["resultado"],
        "additionalProperties": False,
    }
    analysis = "analisis-" + tag
    final = "entrega-" + tag
    tasks = [
        {
            "id": analysis,
            "employee": analyst,
            "kind": "analisis",
            "schema": contract,
            "description": brief,
            "instructions": "Resume las necesidades del Consejo.",
        }
    ]
    dependencies = []
    if len(ctx["tasks"]) + 1 < ctx["max_tasks"] and ctx["max_depth"] >= 2:
        tasks[0]["parent"] = final
        tasks.append(
            {
                "id": final,
                "kind": "hito",
                "employee": "ceo",
                "schema": contract,
                "description": brief,
                "instructions": "Consolida el análisis.",
            }
        )
        dependencies.append({"task": final, "needs_task": analysis})
    return {"departments": [], "employees": employees, "tasks": tasks, "dependencies": dependencies}


class MockProvider:
    def __init__(self):
        self.calls: list[Request] = []

    def generate(self, request):
        self.calls.append(deepcopy(request))
        ctx = request.context
        if request.kind == "plan":
            payload = _mock_plan(ctx)
            report = "Plan simulado del encargo."
        elif request.kind in ("operativa", "analisis", "integracion"):
            payload = {"resultado": ctx["descripcion"]}
            report = "Entrega simulada."
        elif request.kind == "catalogo":
            if "ultimo_rechazado" in ctx:
                payload = deepcopy(ctx["ultimo_rechazado"]["payload_json"])
                for error in ctx["errores_json"]:
                    if error["ruta"] == ["productos", 0, "precio_centimos"]:
                        item = payload["productos"][0]
                        item["precio_centimos"] = int(item["precio_centimos"])
            else:
                payload = {
                    "productos": [
                        {"sku": "A", "precio_centimos": "125"},
                        {"sku": "B", "precio_centimos": 250},
                    ]
                }
            report = "Dos productos para la API interna."
        elif request.kind == "acceso":
            approved = "Decisión del Consejo" in ctx["instrucciones"]
            payload = {"ambito": "interno" if approved else "externo"}
            report = "Ámbito de acceso propuesto para la API."
        elif request.kind == "hito":
            if "ultimo_rechazado" in ctx:
                payload = deepcopy(ctx["ultimo_rechazado"]["payload_json"])
                for error in ctx["errores_json"]:
                    if "valor_origen" in error and error["regla"] == "required":
                        parent = payload
                        for key in error["ruta"][:-1]:
                            parent = parent[key]
                        parent[error["ruta"][-1]] = error["valor_origen"]
            else:
                validator = Draft202012Validator(ctx["contrato"], registry=Registry())
                inputs = [i["payload_json"] for i in ctx["inputs"]]
                payload = next(
                    (item for item in inputs if validator.is_valid(item)),
                    inputs[0] if inputs else {"resultado": ctx["descripcion"]},
                )
            report = "Resultado consolidado del hito."
        else:
            raise ProviderError("Tipo desconocido")
        return Result(
            report,
            payload,
            request.kind,
            request.model,
            len(canonical(ctx)) // 4 + 1,
            len(canonical(payload)) // 4 + 1,
            120 if request.model == "mock-pro" else 60,
        )
