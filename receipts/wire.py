"""The schema actually sent to Claude for structured output.

The API limits a schema to 24 optional and 16 nullable fields. Our internal models
use Optional everywhere, so we derive a "wire" twin: every field required, text
fields as plain strings ("" = not on the document), only numbers left nullable.
`to_internal` turns the answer back into the internal model.
"""

from __future__ import annotations

import types
import typing
from functools import lru_cache
from typing import Any, List, Optional, Union, get_args, get_origin

from pydantic import BaseModel, Field, create_model


def _unwrap_optional(tp):
    if get_origin(tp) in (Union, types.UnionType):
        args = [a for a in get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return args[0], True
    return tp, False


@lru_cache(maxsize=None)
def wire_model(model: type[BaseModel]) -> type[BaseModel]:
    fields: dict[str, Any] = {}
    for name, f in model.model_fields.items():
        tp, optional = _unwrap_optional(f.annotation)
        desc = f.description or ""
        if isinstance(tp, type) and issubclass(tp, BaseModel):
            tp = wire_model(tp)
        elif get_origin(tp) in (list, List):
            (inner,) = get_args(tp)
            if isinstance(inner, type) and issubclass(inner, BaseModel):
                inner = wire_model(inner)
            tp = List[inner]
        if optional and tp is str:
            new_tp, desc = str, (desc + " " if desc else "") + 'Empty string "" if not on the document.'
        elif optional:
            new_tp = Optional[tp]  # numbers: null when not printed
        else:
            new_tp = tp
        fields[name] = (new_tp, Field(..., description=desc or None))
    return create_model(model.__name__ + "Wire", **fields)


def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, str) and value.strip() == "":
        return None
    return value


def to_internal(model: type[BaseModel], wire_obj: BaseModel) -> BaseModel:
    data = _clean(wire_obj.model_dump(mode="json"))
    # Required list/text fields that came back empty keep their internal defaults.
    data = {k: v for k, v in data.items() if v is not None or model.model_fields[k].is_required() is False}
    return model.model_validate(data)


def schema_stats(model: type[BaseModel]) -> dict:
    """Count optional and nullable properties the way the API does (all nested objects)."""
    from anthropic.lib._parse._transform import transform_schema

    schema = transform_schema(model)
    optional = unions = 0

    def walk(node):
        nonlocal optional, unions
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                req = set(node.get("required", []))
                for k, p in node["properties"].items():
                    if k not in req:
                        optional += 1
                    if "anyOf" in p or isinstance(p.get("type"), list):
                        unions += 1
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    return {"optional": optional, "unions": unions}
