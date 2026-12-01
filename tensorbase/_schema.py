"""Input and output schemas: ``@app.endpoint(inputs=Inputs, outputs=Outputs)``.

A schema is a dataclass or a pydantic model (v1 or v2). The runner validates a call's JSON
arguments into an ``Inputs`` instance and calls the handler with it; what the handler returns
(an ``Outputs``, or a dict) is validated against ``Outputs`` and sent as JSON. Invalid input is
answered with HTTP 422 (endpoints) or a ``ValidationError`` (functions and task queues), with
the problems listed by field.

Dataclass fields understand str, int, float, bool, Any, Optional/Union, Literal, list/List[X],
dict/Dict[str, X], tuple, nested dataclasses and pydantic models; other annotations accept
values that are already of that type. Only the standard library is used.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from typing import Any, List, Optional

_UnionType = getattr(types, "UnionType", None)  # X | Y (Python 3.10+)


def _is_union(origin) -> bool:
    return origin is typing.Union or (_UnionType is not None and origin is _UnionType)


class ValidationError(Exception):
    """Input (or output) that does not match its schema. ``errors`` is a list of
    ``{"loc": "field.sub", "msg": "..."}``."""

    def __init__(self, errors: List[dict], what: str = "input"):
        self.errors = errors
        self.what = what
        super().__init__(f"invalid {what}: " + "; ".join(f"{e['loc'] or '(root)'}: {e['msg']}" for e in errors))


def _pydantic(schema) -> int:
    """2 or 1 for pydantic models, 0 otherwise."""
    if hasattr(schema, "model_validate") and hasattr(schema, "model_dump"):
        return 2
    if hasattr(schema, "parse_obj") and hasattr(schema, "__fields__"):
        return 1
    return 0


def is_schema(schema) -> bool:
    return isinstance(schema, type) and (dataclasses.is_dataclass(schema) or _pydantic(schema) > 0)


def check(schema) -> None:
    if schema is not None and not is_schema(schema):
        raise TypeError(f"{schema!r} is not a schema: use a dataclass or a pydantic model")


def _loc(path: str, key: Any) -> str:
    return f"{path}.{key}" if path else str(key)


def _type_name(tp) -> str:
    return getattr(tp, "__name__", None) or str(tp).replace("typing.", "")


def _coerce(tp, v, path: str, errors: List[dict]):
    if tp is Any or tp is object:
        return v
    if isinstance(tp, str):  # an unresolved forward reference
        return v
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if _is_union(origin):
        if v is None and type(None) in args:
            return None
        for a in args:
            if a is type(None):
                continue
            sub: List[dict] = []
            out = _coerce(a, v, path, sub)
            if not sub:
                return out
        errors.append({"loc": path, "msg": "expected " + " or ".join(_type_name(a) for a in args)})
        return v
    if origin is typing.Literal:
        if v not in args:
            errors.append({"loc": path, "msg": "must be one of " + ", ".join(json.dumps(a) for a in args)})
        return v
    if origin in (list, List, tuple, set, frozenset) or tp in (list, tuple):
        if not isinstance(v, (list, tuple)):
            errors.append({"loc": path, "msg": "expected a list"})
            return v
        if origin is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
            if len(v) != len(args):
                errors.append({"loc": path, "msg": f"expected {len(args)} items"})
                return v
            return tuple(_coerce(a, x, _loc(path, i), errors) for i, (a, x) in enumerate(zip(args, v)))
        item = args[0] if args else Any
        out = [_coerce(item, x, _loc(path, i), errors) for i, x in enumerate(v)]
        return tuple(out) if origin is tuple or tp is tuple else out
    if origin is dict or tp is dict:
        if not isinstance(v, dict):
            errors.append({"loc": path, "msg": "expected an object"})
            return v
        val = args[1] if len(args) == 2 else Any
        return {k: _coerce(val, x, _loc(path, k), errors) for k, x in v.items()}
    if is_schema(tp):
        try:
            return validate(tp, v, path)
        except ValidationError as e:
            errors.extend(e.errors)
            return v
    if tp is bool:
        if not isinstance(v, bool):
            errors.append({"loc": path, "msg": "expected true or false"})
        return v
    if tp is int:
        if isinstance(v, bool) or not isinstance(v, int):
            if isinstance(v, float) and v.is_integer():
                return int(v)
            errors.append({"loc": path, "msg": "expected an integer"})
        return v
    if tp is float:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            errors.append({"loc": path, "msg": "expected a number"})
            return v
        return float(v)
    if tp is str:
        if not isinstance(v, str):
            errors.append({"loc": path, "msg": "expected a string"})
        return v
    if isinstance(tp, type) and not isinstance(v, tp):
        errors.append({"loc": path, "msg": f"expected {_type_name(tp)}"})
    return v


def validate(schema, data, path: str = "") -> Any:
    """data (a dict, or already a schema instance) as a schema instance; raises ValidationError."""
    if isinstance(data, schema):
        return data
    kind = _pydantic(schema)
    if kind:
        try:
            return schema.model_validate(data) if kind == 2 else schema.parse_obj(data)
        except Exception as e:  # noqa: BLE001 - pydantic's ValidationError
            errs = getattr(e, "errors", None)
            if callable(errs):
                out = []
                for x in errs():
                    loc = ".".join(str(p) for p in x.get("loc", ()))
                    out.append({"loc": _loc(path, loc) if loc else path, "msg": str(x.get("msg", ""))})
                raise ValidationError(out) from None
            raise ValidationError([{"loc": path, "msg": str(e)}]) from None
    if not isinstance(data, dict):
        raise ValidationError([{"loc": path, "msg": "expected an object"}])
    try:
        hints = typing.get_type_hints(schema)
    except Exception:  # noqa: BLE001 - unresolvable annotations: check names only
        hints = {}
    errors: List[dict] = []
    fields = {f.name: f for f in dataclasses.fields(schema) if f.init}
    for k in data:
        if k not in fields:
            errors.append({"loc": _loc(path, k), "msg": "unknown field"})
    kwargs = {}
    for name, f in fields.items():
        if name not in data:
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:  # type: ignore[misc]
                errors.append({"loc": _loc(path, name), "msg": "field required"})
            continue
        kwargs[name] = _coerce(hints.get(name, Any), data[name], _loc(path, name), errors)
    if errors:
        raise ValidationError(errors)
    return schema(**kwargs)


def _plainify(v):
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return {f.name: _plainify(getattr(v, f.name)) for f in dataclasses.fields(v)}
    if _pydantic(type(v)) == 2:
        return v.model_dump(mode="json")
    if _pydantic(type(v)) == 1:
        return json.loads(v.json())
    if isinstance(v, dict):
        return {k: _plainify(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plainify(x) for x in v]
    return v


def dump(schema, value) -> Any:
    """value (a schema instance or a dict) validated against schema, as plain JSON values."""
    try:
        return _plainify(validate(schema, _plainify(value) if not isinstance(value, schema) else value))
    except ValidationError as e:
        raise ValidationError(e.errors, "output") from None


def json_schema(schema) -> Optional[dict]:
    """The JSON Schema of a schema (pydantic's own, or derived from a dataclass)."""
    if schema is None:
        return None
    kind = _pydantic(schema)
    if kind == 2:
        return schema.model_json_schema()
    if kind == 1:
        return schema.schema()

    def of(tp) -> dict:
        origin, args = typing.get_origin(tp), typing.get_args(tp)
        if _is_union(origin):
            return {"anyOf": [of(a) for a in args]}
        if origin is typing.Literal:
            return {"enum": list(args)}
        if origin in (list, tuple, set) or tp in (list, tuple):
            return {"type": "array", "items": of(args[0]) if args else {}}
        if origin is dict or tp is dict:
            return {"type": "object", "additionalProperties": of(args[1]) if len(args) == 2 else {}}
        if is_schema(tp):
            return json_schema(tp) or {}
        return {str: {"type": "string"}, int: {"type": "integer"}, float: {"type": "number"}, bool: {"type": "boolean"},
                type(None): {"type": "null"}}.get(tp, {})

    try:
        hints = typing.get_type_hints(schema)
    except Exception:  # noqa: BLE001
        hints = {}
    props, required = {}, []
    for f in dataclasses.fields(schema):
        props[f.name] = of(hints.get(f.name, Any))
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:  # type: ignore[misc]
            required.append(f.name)
    out = {"title": schema.__name__, "type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = required
    return out
