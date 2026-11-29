"""Small JSON-Schema validator for the subset our model schemas use.

Every model reply that was asked for JSON is checked against its schema, whether Ollama constrained
the output (`format`) or the model was only told the schema in the prompt (models such as qwen3.5 on
MLX can't do constrained output at all). Supported keywords: type (incl. lists of types), properties,
required, enum, items, minItems, maxItems, minimum, maximum, minLength, maxLength.
"""
from __future__ import annotations

_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool, "null": type(None),
}


def _is_type(v, t: str) -> bool:
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    py = _TYPES.get(t)
    return py is not None and isinstance(v, py)


def validate(value, schema: dict, path: str = "$", errors: list | None = None, limit: int = 20) -> list[str]:
    """Return a list of human-readable problems (empty = valid)."""
    errors = [] if errors is None else errors
    if len(errors) >= limit or not isinstance(schema, dict):
        return errors
    t = schema.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        if not any(_is_type(value, x) for x in types):
            errors.append(f"{path}: expected {' or '.join(types)}, got {type(value).__name__}")
            return errors
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} is below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} is above the maximum {schema['maximum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                errors.append(f"{path}: missing required field '{k}'")
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                validate(value[k], sub, f"{path}.{k}", errors, limit)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: needs at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: has {len(value)} items, at most {schema['maxItems']} allowed")
        if isinstance(schema.get("items"), dict):
            for i, v in enumerate(value):
                validate(v, schema["items"], f"{path}[{i}]", errors, limit)
    return errors
