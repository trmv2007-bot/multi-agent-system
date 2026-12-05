"""Turn a schema into an instruction, and a model's reply into a validated object.

Three jobs live here, in the order they run:

1. :func:`render_schema_instruction` writes the compact, prose-free schema
   sentence the adapters append to a prompt.
2. :func:`load_json` parses a reply in two stages. The deterministic stage is
   free: strip the BOM, unwrap a markdown fence, cut the outermost object or
   array out of surrounding prose, drop trailing commas, quote single-quoted
   keys. Only when that fails does the supervisor spend a model call on a
   repair, so a reply a regex could have fixed is reported as ``ok`` and never
   as ``repaired``.
3. :class:`ParseFailure` carries a short message a model can act on
   (``expected property "claims"``, ``trailing comma at char 42``) instead of a
   pydantic dump.

Schemas arrive either as a pydantic model class or as a mapping holding JSON
Schema. A mapping is compiled to a pydantic model for validation: object
properties become fields, ``required`` decides optionality, ``enum`` becomes a
``Literal``, ``anyOf`` becomes a union, ``$ref`` is resolved against ``$defs``,
and unsupported keywords degrade to ``Any`` rather than failing the parse.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Union

from pydantic import BaseModel, ConfigDict, RootModel, ValidationError, create_model

from mas.providers.types import ResponseSchema

_MAX_DEPTH: Final = 12


class ParseFailure(Exception):
    """A reply that is not the JSON the schema asked for.

    ``message`` is deliberately short and model-readable: it goes into the
    repair prompt and the trace, not into a stack trace.
    """

    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
        position: int | None = None,
        repairs: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        self.path = path
        self.position = position
        self.repairs = tuple(repairs)

    def __repr__(self) -> str:
        return f"ParseFailure(message={self.message!r})"


@dataclass(frozen=True)
class ParsedJson:
    """A validated object and the deterministic repairs it took to get there."""

    data: BaseModel
    repairs: tuple[str, ...] = ()

    @property
    def repaired(self) -> bool:
        return bool(self.repairs)


# ---------------------------------------------------------------------------
# Deterministic repairs
# ---------------------------------------------------------------------------

_BOM: Final = "\ufeff"
_FENCE: Final = re.compile(r"```[ \t]*[A-Za-z0-9_+-]*[ \t]*\r?\n?(.*?)```", re.DOTALL)
_SINGLE_QUOTED_KEY: Final = re.compile(r"([{,]\s*)'([^'\\\n]{1,120})'(\s*:)")


def strip_bom(text: str) -> tuple[str, bool]:
    if text.startswith(_BOM):
        return text[len(_BOM) :], True
    return text, False


def strip_code_fences(text: str) -> tuple[str, bool]:
    """Unwrap the first fenced block, if the reply is wrapped in one."""
    match = _FENCE.search(text)
    if match is None:
        return text, False
    return match.group(1).strip("\r\n"), True


def _balanced_end(text: str, start: int) -> int | None:
    """Index just past the value that opens at ``start``, or ``None``."""
    depth = 0
    in_string = False
    escaped = False
    quote = ""
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                in_string = False
            continue
        if char in "\"'":
            in_string = True
            quote = char
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def extract_outermost(text: str) -> tuple[str, bool]:
    """Cut the first balanced object or array out of surrounding prose."""
    stripped = text.strip()
    if not stripped:
        return text, False
    start = next((index for index, char in enumerate(stripped) if char in "{["), None)
    if start is None:
        return text, False
    end = _balanced_end(stripped, start)
    if end is None:
        return text, False
    candidate = stripped[start:end]
    return candidate, candidate != stripped


def remove_trailing_commas(text: str) -> tuple[str, bool]:
    """Drop a comma that sits directly before ``}`` or ``]``."""
    out: list[str] = []
    changed = False
    in_string = False
    escaped = False
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                in_string = False
            index += 1
            continue
        if char in "\"'":
            in_string = True
            quote = char
            out.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < len(text) and text[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < len(text) and text[lookahead] in "}]":
                changed = True
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out), changed


def quote_single_quoted_keys(text: str) -> tuple[str, bool]:
    """Rewrite ``{'key': 1}`` to ``{"key": 1}``; values are left alone."""
    new_text, count = _SINGLE_QUOTED_KEY.subn(r'\1"\2"\3', text)
    return new_text, count > 0


def deterministic_repairs(text: str) -> tuple[str, tuple[str, ...]]:
    """Apply every free repair until the text stops changing."""
    repairs: list[str] = []
    current = text
    steps = (
        ("stripped BOM", strip_bom),
        ("unwrapped markdown fence", strip_code_fences),
        ("extracted outermost JSON value", extract_outermost),
        ("removed trailing comma", remove_trailing_commas),
        ("quoted single-quoted keys", quote_single_quoted_keys),
    )
    for _ in range(3):
        changed_any = False
        for label, step in steps:
            updated, changed = step(current)
            if changed:
                current = updated
                changed_any = True
                if label not in repairs:
                    repairs.append(label)
        if not changed_any:
            break
    return current, tuple(repairs)


# ---------------------------------------------------------------------------
# Error messages
# ---------------------------------------------------------------------------


def _json_error(text: str, exc: json.JSONDecodeError) -> ParseFailure:
    position = exc.pos
    stripped = text.rstrip()
    if position >= len(stripped) and stripped:
        message = f"unexpected end of input at char {position} (truncated JSON)"
    elif re.search(r",\s*[}\]]", text[max(0, position - 1) : position + 2]):
        message = f"trailing comma at char {position}"
    else:
        message = f"{exc.msg} at char {position}"
    return ParseFailure(message, position=position)


def _loc_path(loc: Sequence[Any]) -> str:
    path = ""
    for part in loc:
        if isinstance(part, int):
            path += f"[{part}]"
        elif path:
            path += f".{part}"
        else:
            path = str(part)
    return path


def _validation_error(exc: ValidationError) -> ParseFailure:
    error = exc.errors()[0]
    error_type = str(error.get("type", ""))
    path = _loc_path(error.get("loc", ()))
    subject = f'property "{path}"' if path else "the value"
    if error_type == "missing":
        message = f'expected property "{path}"'
    elif error_type in {"string_type", "string_parsing", "string_unicode"}:
        message = f"{subject} should be a string"
    elif error_type in {"int_type", "int_parsing", "int_from_float"}:
        message = f"{subject} should be an integer"
    elif error_type in {"float_type", "float_parsing", "decimal_type"}:
        message = f"{subject} should be a number"
    elif error_type in {"bool_type", "bool_parsing"}:
        message = f"{subject} should be a boolean"
    elif error_type.startswith(("list", "tuple", "set")):
        message = f"{subject} should be an array"
    elif error_type.startswith(("dict", "model")):
        message = f"{subject} should be an object"
    elif error_type == "literal_error":
        message = f"{subject} must be one of {error.get('expected', 'the allowed values')}"
    else:
        message = f"{subject}: {error.get('msg', 'is invalid')}"
    return ParseFailure(message, path=path)


# ---------------------------------------------------------------------------
# JSON Schema -> pydantic
# ---------------------------------------------------------------------------

_SCALARS: Final[dict[str, Any]] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "null": type(None),
}


def schema_mapping(schema: ResponseSchema) -> dict[str, Any]:
    """Normalise a pydantic model or a JSON Schema mapping to a mapping."""
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return schema.model_json_schema()
    if isinstance(schema, Mapping):
        return dict(schema)
    raise TypeError(f"schema must be a pydantic model or a JSON Schema mapping, got {schema!r}")


def _resolve(node: Mapping[str, Any], spec: Mapping[str, Any]) -> Mapping[str, Any]:
    seen = 0
    current: Mapping[str, Any] = node
    while "$ref" in current and seen < _MAX_DEPTH:
        ref = str(current["$ref"])
        if not ref.startswith("#/"):
            return {}
        target: Any = spec
        for part in ref[2:].split("/"):
            if not isinstance(target, Mapping) or part not in target:
                return {}
            target = target[part]
        if not isinstance(target, Mapping):
            return {}
        current = target
        seen += 1
    return current


def _literal(values: Sequence[Any]) -> Any:
    return Literal[tuple(values)]  # type: ignore[valid-type]


def _union(types: Sequence[Any]) -> Any:
    if not types:
        return Any
    merged: Any = types[0]
    for item in types[1:]:
        merged = Union[merged, item]  # noqa: UP007 - built at runtime from a schema
    return merged


def _optional(annotation: Any) -> Any:
    if annotation is Any:
        return Any
    return _union([annotation, type(None)])


def _array_type(node: Mapping[str, Any], spec: Mapping[str, Any], depth: int) -> Any:
    items = node.get("items")
    item_type = _type_for(items, spec, depth + 1) if isinstance(items, Mapping) else Any
    return list[item_type]  # type: ignore[valid-type]


def _object_type(node: Mapping[str, Any], spec: Mapping[str, Any], depth: int) -> Any:
    properties = node.get("properties")
    if isinstance(properties, Mapping) and properties:
        return _object_model(properties, node.get("required") or [], spec, depth + 1)
    additional = node.get("additionalProperties")
    if isinstance(additional, Mapping):
        value_type = _type_for(additional, spec, depth + 1)
        return dict[str, value_type]  # type: ignore[valid-type]
    return dict[str, Any]


def _type_for(  # noqa: C901, PLR0911 - one return per schema shape
    node: Mapping[str, Any], spec: Mapping[str, Any], depth: int
) -> Any:
    """A Python type for one JSON Schema node; ``Any`` for what we do not model."""
    if depth > _MAX_DEPTH:
        return Any
    node = _resolve(node, spec)
    if not node:
        return Any
    if "anyOf" in node or "oneOf" in node:
        variants = node.get("anyOf") or node.get("oneOf") or []
        return _union([_type_for(item, spec, depth + 1) for item in variants])
    if "enum" in node:
        values = [value for value in node["enum"] if isinstance(value, (str, int, bool, float))]
        if values:
            return _literal(values)
    if "const" in node:
        return _literal([node["const"]])
    declared = node.get("type")
    if isinstance(declared, list):
        return _union([_SCALARS.get(str(item), Any) for item in declared])
    if declared == "array":
        return _array_type(node, spec, depth)
    if declared == "object" or "properties" in node:
        return _object_type(node, spec, depth)
    if declared is None:
        return Any
    return _SCALARS.get(str(declared), Any)


def _object_model(
    properties: Mapping[str, Any],
    required: Sequence[str],
    spec: Mapping[str, Any],
    depth: int,
) -> type[BaseModel]:
    fields: dict[str, tuple[Any, Any]] = {}
    for name, node in properties.items():
        if not isinstance(node, Mapping):
            continue
        annotation = _type_for(node, spec, depth)
        fields[name] = (annotation, ...) if name in required else (_optional(annotation), None)
    model: type[BaseModel] = create_model(  # type: ignore[call-overload]
        f"Parsed{depth}",
        __config__=ConfigDict(extra="allow"),
        **fields,
    )
    return model


def compile_schema(schema: ResponseSchema) -> type[BaseModel]:
    """A pydantic model that validates ``schema``, generating one if needed."""
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return schema
    spec = schema_mapping(schema)
    root = _resolve(spec, spec)
    if root.get("type") == "object" or "properties" in root:
        properties = root.get("properties")
        if isinstance(properties, Mapping) and properties:
            return _object_model(properties, root.get("required") or [], spec, 0)
        return create_model("ParsedObject", __config__=ConfigDict(extra="allow"))
    root_type = _type_for(root, spec, 0)
    return RootModel[root_type]  # type: ignore[valid-type, return-value]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def load_json(text: str, schema: ResponseSchema) -> ParsedJson:
    """Parse and validate ``text``. Raises :class:`ParseFailure`."""
    if not isinstance(text, str) or not text.strip():
        raise ParseFailure("the reply was empty, expected a JSON value")
    model = compile_schema(schema)
    cleaned, repairs = deterministic_repairs(text)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        failure = _json_error(cleaned, exc)
        raise ParseFailure(failure.message, position=failure.position, repairs=repairs) from None
    try:
        data = model.model_validate(payload)
    except ValidationError as exc:
        failure = _validation_error(exc)
        raise ParseFailure(failure.message, path=failure.path, repairs=repairs) from None
    return ParsedJson(data=data, repairs=repairs)


def parse_json(text: str, schema: ResponseSchema) -> BaseModel:
    """The validated object, without the repair bookkeeping."""
    return load_json(text, schema).data


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------


def _render_object(node: Mapping[str, Any], spec: Mapping[str, Any], depth: int) -> str:
    properties = node.get("properties")
    if isinstance(properties, Mapping) and properties:
        required = set(node.get("required") or [])
        fields = []
        for name, child in properties.items():
            if not isinstance(child, Mapping):
                continue
            marker = "" if name in required else "?"
            fields.append(f'"{name}": {_render_type(child, spec, depth + 1)}{marker}')
        return "{" + ", ".join(fields) + "}"
    additional = node.get("additionalProperties")
    if isinstance(additional, Mapping):
        return "{string: " + _render_type(additional, spec, depth + 1) + "}"
    return "object"


def _render_type(  # noqa: PLR0911 - one return per schema shape
    node: Mapping[str, Any], spec: Mapping[str, Any], depth: int = 0
) -> str:
    if depth > _MAX_DEPTH:
        return "any"
    node = _resolve(node, spec)
    if not node:
        return "any"
    if "anyOf" in node or "oneOf" in node:
        variants = node.get("anyOf") or node.get("oneOf") or []
        rendered = [_render_type(item, spec, depth + 1) for item in variants]
        return " | ".join(dict.fromkeys(rendered))
    if "enum" in node:
        return " | ".join(json.dumps(value) for value in node["enum"])
    if "const" in node:
        return json.dumps(node["const"])
    declared = node.get("type")
    if isinstance(declared, list):
        return " | ".join(str(item) for item in declared)
    if declared == "array":
        items = node.get("items")
        inner = _render_type(items, spec, depth + 1) if isinstance(items, Mapping) else "any"
        return f"[{inner}]"
    if declared == "object" or "properties" in node:
        return _render_object(node, spec, depth)
    if declared is None:
        return "any"
    return str(declared)


def _object_fields(spec: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    root = _resolve(spec, spec)
    properties = root.get("properties")
    if not isinstance(properties, Mapping):
        return [], []
    required = set(root.get("required") or [])
    required_names = [name for name in properties if name in required]
    optional_names = [name for name in properties if name not in required]
    return required_names, optional_names


def render_schema_instruction(schema: ResponseSchema) -> str:
    """A compact instruction carrying field names and types, and nothing else."""
    spec = schema_mapping(schema)
    shape = _render_type(spec, spec)
    required, optional = _object_fields(spec)
    lines = [
        "Return only JSON and nothing else: no prose, no markdown fences, no comments.",
        f"Shape: {shape}",
    ]
    if optional:
        lines.append("Fields marked ? may be omitted.")
    if required:
        lines.append("Required: " + ", ".join(required))
    return "\n".join(lines)
