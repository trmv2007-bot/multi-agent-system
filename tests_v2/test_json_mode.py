"""JSON mode: prompt rendering, deterministic repairs, typed parse failures."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field

from mas.json_mode import (
    ParseFailure,
    deterministic_repairs,
    load_json,
    parse_json,
    render_schema_instruction,
)


class Claim(BaseModel):
    text: str
    source: str | None = None


class Answer(BaseModel):
    answer: str
    claims: list[Claim] = Field(default_factory=list)
    confidence: float | None = None


class Kinded(BaseModel):
    kind: str


def test_the_instruction_names_every_field_and_type() -> None:
    instruction = render_schema_instruction(Answer)
    assert "Return only JSON" in instruction
    assert '"answer": string' in instruction
    assert '"claims": [{"text": string, "source": string | null?}]?' in instruction
    assert '"confidence": number | null?' in instruction
    assert "Required: answer" in instruction
    assert "Fields marked ? may be omitted." in instruction


def test_the_instruction_renders_enums_and_mapping_schemas() -> None:
    instruction = render_schema_instruction(
        {
            "type": "object",
            "properties": {
                "answer": {"type": "string"},
                "kind": {"enum": ["a", "b"]},
            },
            "required": ["answer", "kind"],
        }
    )
    assert '"kind": "a" | "b"' in instruction
    assert "Required: answer, kind" in instruction


def test_a_clean_reply_needs_no_repair() -> None:
    parsed = load_json('{"answer": "x", "claims": []}', Answer)
    assert parsed.repairs == ()
    assert parsed.repaired is False
    assert parsed.data.answer == "x"


def test_fences_are_stripped_without_a_model_repair() -> None:
    parsed = load_json('```json\n{"answer": "x", "claims": []}\n```', Answer)
    assert parsed.repairs == ("unwrapped markdown fence",)
    assert parsed.data.answer == "x"


def test_prose_around_the_object_is_cut_away() -> None:
    parsed = load_json('Sure! Here you go:\n{"answer": "x"} — hope that helps.', Answer)
    assert "extracted outermost JSON value" in parsed.repairs
    assert parsed.data.answer == "x"


def test_trailing_commas_and_single_quoted_keys_are_fixed() -> None:
    parsed = load_json("{'answer': \"x\", 'claims': [],}", Answer)
    assert "removed trailing comma" in parsed.repairs
    assert "quoted single-quoted keys" in parsed.repairs
    assert parsed.data.answer == "x"


def test_a_bom_is_stripped() -> None:
    parsed = load_json('\ufeff{"answer": "x"}', Answer)
    assert "stripped BOM" in parsed.repairs
    assert parsed.data.answer == "x"


def test_deterministic_repairs_are_idempotent() -> None:
    cleaned, repairs = deterministic_repairs('{"answer": "x",}')
    assert cleaned == '{"answer": "x"}'
    assert repairs == ("removed trailing comma",)
    assert deterministic_repairs(cleaned) == (cleaned, ())


def test_a_missing_property_names_the_property() -> None:
    with pytest.raises(ParseFailure) as caught:
        load_json('{"claims": []}', Answer)
    assert caught.value.message == 'expected property "answer"'


def test_a_wrong_type_names_the_property_and_the_type() -> None:
    with pytest.raises(ParseFailure) as caught:
        load_json('{"answer": 3}', Answer)
    assert caught.value.message == 'property "answer" should be a string'


def test_a_nested_error_keeps_its_path() -> None:
    with pytest.raises(ParseFailure) as caught:
        load_json('{"answer": "x", "claims": [{"text": 1}]}', Answer)
    assert caught.value.message == 'property "claims[0].text" should be a string'


def test_a_trailing_comma_message_points_at_the_comma() -> None:
    # load_json repairs trailing commas before parsing, so exercise the message
    # on the one shape the free pass cannot fix: a doubled comma.
    import json

    from mas.json_mode import _json_error

    text = '{"answer": "x",,}'
    with pytest.raises(json.JSONDecodeError) as caught:
        json.loads(text)
    failure = _json_error(text, caught.value)
    assert failure.message.startswith("trailing comma at char")


def test_truncated_json_says_so() -> None:
    with pytest.raises(ParseFailure) as caught:
        load_json('{"answer": "x", "claims": [', Answer)
    assert "truncated JSON" in caught.value.message or "unexpected end" in caught.value.message


def test_empty_text_is_a_failure_not_an_empty_object() -> None:
    with pytest.raises(ParseFailure, match="empty"):
        load_json("   ", Answer)


def test_a_mapping_schema_is_compiled_and_validated() -> None:
    schema = {
        "type": "object",
        "properties": {
            "answer": {"type": "string"},
            "kind": {"enum": ["a", "b"]},
            "scores": {"type": "array", "items": {"type": "integer"}},
        },
        "required": ["answer", "kind"],
    }
    parsed = parse_json('{"answer": "x", "kind": "a", "scores": [1, 2]}', schema)
    assert parsed.model_dump()["answer"] == "x"
    with pytest.raises(ParseFailure, match=r"must be one of"):
        parse_json('{"answer": "x", "kind": "c"}', schema)
    with pytest.raises(ParseFailure, match="should be an array"):
        parse_json('{"answer": "x", "kind": "a", "scores": 3}', schema)
    with pytest.raises(ParseFailure, match='expected property "kind"'):
        parse_json('{"answer": "x"}', schema)


def test_defs_and_refs_are_resolved() -> None:
    schema = {
        "type": "object",
        "properties": {"claim": {"$ref": "#/$defs/Claim"}},
        "required": ["claim"],
        "$defs": {
            "Claim": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            }
        },
    }
    parsed = parse_json('{"claim": {"text": "hello"}}', schema)
    assert parsed.model_dump()["claim"] == {"text": "hello"}
    with pytest.raises(ParseFailure, match=r'expected property "claim\.text"'):
        parse_json('{"claim": {}}', schema)


def test_a_root_array_schema_returns_a_root_model() -> None:
    parsed = parse_json("[1, 2, 3]", {"type": "array", "items": {"type": "integer"}})
    assert parsed.model_dump() == [1, 2, 3]
    with pytest.raises(ParseFailure, match="should be an integer"):
        parse_json('[1, "two"]', {"type": "array", "items": {"type": "integer"}})


def test_generated_models_keep_extra_keys() -> None:
    parsed = parse_json(
        '{"answer": "x", "extra": 1}',
        {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]},
    )
    assert parsed.model_dump()["extra"] == 1


def test_an_optional_union_accepts_either_arm() -> None:
    schema = {
        "type": "object",
        "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
        "required": ["value"],
    }
    assert parse_json('{"value": "x"}', schema).model_dump()["value"] == "x"
    assert parse_json('{"value": 2}', schema).model_dump()["value"] == 2


def test_single_quoted_values_are_not_silently_rewritten() -> None:
    with pytest.raises(ParseFailure):
        load_json("{'answer': 'x'}", Answer)
