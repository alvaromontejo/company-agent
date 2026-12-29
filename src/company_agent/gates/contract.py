import json

from jsonschema import Draft202012Validator
from referencing import Registry

from ..core.models import canonical


def _source_hint(inputs, path, instance):
    """Solo un valor pequeño, inequívoco y en la misma ruta de una entrada declarada."""
    candidates = {}
    for source in inputs:
        value = source["payload_json"]
        try:
            for key in path[:-1]:
                if not isinstance(value, (dict, list)):
                    raise TypeError
                value = value[key]
            if not isinstance(value, dict):
                continue
            # Evitar asociar valores por posición si la consolidación reordenó filas.
            if any(isinstance(key, int) for key in path):
                common = instance.keys() & value.keys()
                if not common or any(instance[k] != value[k] for k in common):
                    return {}
            value = value[path[-1]]
        except (KeyError, IndexError, TypeError):
            continue
        encoded = canonical(value)
        if len(encoded.encode("utf-8")) > 2048:
            return {}
        candidates[encoded] = {"valor_origen": value, "sha256_origen": source["sha256"]}
    return next(iter(candidates.values())) if len(candidates) == 1 else {}


def validate(task, delivery, inputs=()):
    schema = json.loads(task["schema_json"])
    payload = json.loads(delivery["payload_json"])
    errors = []
    if delivery["tipo_esquema"] != task["kind"]:
        errors.append({"ruta": [], "regla": "tipo_esquema", "esperado": task["kind"]})
    # Un contrato antiguo con referencias externas tampoco debe activar la red.
    for error in Draft202012Validator(schema, registry=Registry()).iter_errors(payload):
        if error.validator == "required":
            # jsonschema genera un error por propiedad ausente. Usa la lista del
            # contrato, sin interpretar el texto localizado del mensaje.
            for field in error.validator_value:
                if field in error.instance:
                    continue
                path = [*error.absolute_path, field]
                item = {
                    "ruta": path,
                    "regla": "required",
                    "esperado": field,
                    "mensaje": "Restituir la propiedad obligatoria",
                    **_source_hint(inputs, path, error.instance),
                }
                if item not in errors:
                    errors.append(item)
            continue
        errors.append(
            {
                "ruta": list(error.absolute_path),
                "regla": error.validator,
                "esperado": error.validator_value,
                "mensaje": f"Corregir el valor según la regla {error.validator}",
            }
        )
    return errors
