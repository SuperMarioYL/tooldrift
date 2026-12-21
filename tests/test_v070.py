"""v0.7.0 regressions and release-surface checks.

* m24 — malformed/non-object ``function.arguments`` payloads keep an explicit
  invalid/non-object state instead of collapsing to an empty object, so a
  Python-repr string, a JSON array and a valid ``"{}"`` produce distinct
  fingerprints and diff as breaking drift.
* m29 — parallel calls to one tool normalize deterministically over every call
  in the bucket (sorted union arg_keys, mixed-state arg_nesting/encoding/id
  format) instead of reading only ``calls[0]``, so array order cannot change the
  shape and later-call drift is not hidden.
* m31 — unknown top-level contract YAML keys (e.g. a misspelled ``expect:``)
  are rejected with a named error instead of being silently dropped into PASS.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import tooldrift
from tooldrift.cli import app
from tooldrift.contract import ArgumentsEncoding, ToolCallIdFormat
from tooldrift.contract_file import ContractFile, ContractFileError
from tooldrift.diff import DeltaSeverity, diff
from tooldrift.probe import Suite, probe_from_fixture

ROOT = Path(__file__).resolve().parent.parent
SUITE = ROOT / "examples" / "suite.weather.yaml"
CONTRACT = ROOT / "examples" / "contract.yaml"

runner = CliRunner()


def test_version_lockstep_v070():
    """Every version surface asserts 0.7.0 so a partial bump fails CI."""
    assert tooldrift.__version__ == "0.7.0"
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "0.7.0"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.7.0"' in pyproject
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [0.7.0]" in changelog
    site = json.loads((ROOT / "web" / "site.json").read_text(encoding="utf-8"))
    assert site["content_version"] == "v0.7.0"


# --------------------------------------------------------------------------- #
# Helpers                                                                       #
# --------------------------------------------------------------------------- #


def _call(
    arguments: Any,
    *,
    name: str = "get_weather",
    call_id: str | None = "call_0_9a8b7c6d5e4f3a2b1c0d9e8f",
) -> dict[str, Any]:
    call: dict[str, Any] = {
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    if call_id is not None:
        call["id"] = call_id
    return call


def _snapshot_for_calls(
    path: Path,
    calls: list[dict[str, Any]],
    *,
    provider: str = "deepseek",
    model: str = "deepseek-chat",
):
    body = {
        "model": model,
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "tool_calls": calls},
            }
        ],
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return probe_from_fixture(
        path,
        provider=provider,
        model_id=model,
        suite=Suite.load(SUITE),
    )


def _arguments_snapshot(tmp_path: Path, arguments: Any, name: str):
    return _snapshot_for_calls(tmp_path / name, [_call(arguments)])


def _write_snapshot(path: Path, snapshot) -> Path:
    path.write_text(snapshot.to_json(), encoding="utf-8")
    return path


def _fingerprint(shape) -> str:
    return json.dumps(shape.model_dump(mode="json"), sort_keys=True)


# --------------------------------------------------------------------------- #
# m24: malformed/non-object arguments keep an explicit distinct state           #
# --------------------------------------------------------------------------- #


def test_malformed_array_and_empty_arguments_are_distinct_and_breaking(tmp_path):
    malformed = _arguments_snapshot(tmp_path, "{'location': 'Shanghai'}", "malformed.json")
    array = _arguments_snapshot(tmp_path, "[1,2,3]", "array.json")
    empty = _arguments_snapshot(tmp_path, "{}", "empty.json")

    shapes = [
        malformed.tools["get_weather"],
        array.tools["get_weather"],
        empty.tools["get_weather"],
    ]
    fingerprints = [_fingerprint(shape) for shape in shapes]
    assert len(set(fingerprints)) == 3

    malformed_shape, array_shape, empty_shape = shapes
    # The valid empty object keeps the v0.6.0 canonical behavior.
    assert empty_shape.arguments_encoding is ArgumentsEncoding.JSON_STRING
    assert empty_shape.arg_keys == []
    assert empty_shape.arg_nesting == {}
    assert empty_shape.arguments_raw_shape == "object"

    # Malformed and non-object payloads never collapse into an ordinary
    # object/json_string empty shape.
    assert malformed_shape.arguments_encoding not in (
        ArgumentsEncoding.JSON_STRING,
        ArgumentsEncoding.OBJECT,
    )
    assert array_shape.arguments_encoding not in (
        ArgumentsEncoding.JSON_STRING,
        ArgumentsEncoding.OBJECT,
    )
    assert malformed_shape.arguments_raw_shape == "invalid_json"
    assert array_shape.arguments_raw_shape == "array"

    files = [
        _write_snapshot(tmp_path / f"snap_{i}.json", snap)
        for i, snap in enumerate((malformed, array, empty))
    ]
    for i in range(len(files)):
        for j in range(i + 1, len(files)):
            res = runner.invoke(
                app, ["diff", str(files[i]), str(files[j]), "--format", "json"]
            )
            assert res.exit_code == 1, res.output
            payload = json.loads(res.stdout)
            fields = [fd for tool in payload["tools"] for fd in tool["fields"]]
            assert any(
                fd["field"] == "arguments_encoding" and fd["severity"] == "breaking"
                for fd in fields
            ), fields


def test_inline_non_object_and_scalar_arguments_are_distinct(tmp_path):
    inline_array = _arguments_snapshot(tmp_path, [1, 2, 3], "inline_array.json")
    scalar = _arguments_snapshot(tmp_path, '"hello"', "scalar.json")

    array_shape = inline_array.tools["get_weather"]
    scalar_shape = scalar.tools["get_weather"]
    assert array_shape.arguments_encoding is ArgumentsEncoding.NON_OBJECT_ARRAY
    assert scalar_shape.arguments_encoding is ArgumentsEncoding.NON_OBJECT_STRING
    assert array_shape.arguments_raw_shape == "array"
    assert scalar_shape.arguments_raw_shape == "string"
    assert diff(inline_array, scalar).is_equivalent is False


def test_valid_object_arguments_still_match_v060_contract(tmp_path):
    as_string = _arguments_snapshot(tmp_path, '{"location": "Shanghai"}', "string.json")
    inline = _arguments_snapshot(tmp_path, {"location": "Shanghai"}, "inline.json")

    string_shape = as_string.tools["get_weather"]
    inline_shape = inline.tools["get_weather"]
    assert string_shape.arguments_encoding is ArgumentsEncoding.JSON_STRING
    assert inline_shape.arguments_encoding is ArgumentsEncoding.OBJECT
    assert string_shape.arg_keys == ["location"]
    assert inline_shape.arg_keys == ["location"]
    assert string_shape.arg_nesting == {"location": "string"}
    assert inline_shape.arg_nesting == {"location": "string"}

    result = diff(as_string, inline)
    fields = {fd.field: fd for tool in result.tools for fd in tool.fields}
    assert fields["arguments_encoding"].severity is DeltaSeverity.BREAKING
    assert fields["arguments_encoding"].old == "json_string"
    assert fields["arguments_encoding"].new == "object"


def test_bundled_deepseek_fixture_shape_is_unchanged():
    snap = probe_from_fixture(
        ROOT / "tests" / "fixtures" / "deepseek_tool_calls.json",
        provider="deepseek",
        model_id="deepseek-chat",
        suite=Suite.load(SUITE),
    )
    weather = snap.tools["get_weather"]
    assert weather.emitted is True
    assert weather.arg_keys == ["location", "unit"]
    assert weather.arg_nesting == {"location": "string", "unit": "string"}
    assert weather.arguments_encoding is ArgumentsEncoding.JSON_STRING
    assert weather.arguments_raw_shape == "object"
    assert weather.parallel_arity == 1
    assert weather.tool_call_id_format is ToolCallIdFormat.OPENAI
    assert weather.finish_reason == "tool_calls"


# --------------------------------------------------------------------------- #
# m29: parallel calls aggregate deterministically over every call               #
# --------------------------------------------------------------------------- #


def test_parallel_calls_are_order_independent(tmp_path):
    calls = [
        _call('{"location": "Beijing", "unit": "c"}', call_id="call_11111111"),
        _call('{"location": "Shanghai"}', call_id="call_22222222"),
    ]
    forward = _snapshot_for_calls(tmp_path / "forward.json", calls)
    reversed_snap = _snapshot_for_calls(tmp_path / "reversed.json", list(reversed(calls)))

    forward_shape = forward.tools["get_weather"]
    reversed_shape = reversed_snap.tools["get_weather"]
    assert _fingerprint(forward_shape) == _fingerprint(reversed_shape)
    assert forward.to_json() == reversed_snap.to_json()
    assert forward_shape.arg_keys == ["location", "unit"]
    assert forward_shape.parallel_arity == 2
    assert forward_shape.arg_nesting["location"] == "string"
    assert forward_shape.arg_nesting["unit"] == "mixed(absent,string)"
    assert diff(forward, reversed_snap).is_equivalent is True


def test_parallel_later_call_argument_change_is_detected(tmp_path):
    base_calls = [
        _call('{"location": "Beijing", "unit": "c"}', call_id="call_11111111"),
        _call('{"location": "Shanghai"}', call_id="call_22222222"),
    ]
    retyped_calls = [
        base_calls[0],
        _call('{"location": "Shanghai", "unit": 3}', call_id="call_22222222"),
    ]
    extra_key_calls = [
        base_calls[0],
        _call('{"location": "Shanghai", "days": 2}', call_id="call_22222222"),
    ]

    base = _snapshot_for_calls(tmp_path / "base.json", base_calls)
    retyped = _snapshot_for_calls(tmp_path / "retyped.json", retyped_calls)
    extra_key = _snapshot_for_calls(tmp_path / "extra.json", extra_key_calls)

    retyped_diff = diff(base, retyped)
    retyped_fields = {fd.field: fd for tool in retyped_diff.tools for fd in tool.fields}
    assert "arg_nesting:unit" in retyped_fields
    assert retyped_fields["arg_nesting:unit"].severity is DeltaSeverity.BREAKING

    extra_diff = diff(base, extra_key)
    extra_fields = {fd.field: fd for tool in extra_diff.tools for fd in tool.fields}
    assert "arg_keys" in extra_fields
    assert "arg_nesting:days" in extra_fields


def test_parallel_mixed_encoding_is_explicit_and_breaking(tmp_path):
    string_calls = [
        _call('{"location": "Beijing"}', call_id="call_11111111"),
        _call('{"location": "Shanghai"}', call_id="call_22222222"),
    ]
    mixed_calls = [
        string_calls[0],
        _call({"location": "Shanghai"}, call_id="call_22222222"),
    ]
    uniform = _snapshot_for_calls(tmp_path / "uniform.json", string_calls)
    mixed = _snapshot_for_calls(tmp_path / "mixed.json", mixed_calls)

    assert uniform.tools["get_weather"].arguments_encoding is ArgumentsEncoding.JSON_STRING
    assert mixed.tools["get_weather"].arguments_encoding is ArgumentsEncoding.MIXED

    result = diff(uniform, mixed)
    assert result.is_equivalent is False
    fields = {fd.field: fd for tool in result.tools for fd in tool.fields}
    assert fields["arguments_encoding"].severity is DeltaSeverity.BREAKING
    assert fields["arguments_encoding"].new == "mixed"


def test_parallel_mixed_id_format_is_marked(tmp_path):
    calls = [
        _call('{"location": "Beijing"}', call_id="call_11111111"),
        _call('{"location": "Shanghai"}', call_id="tool-2"),
    ]
    snap = _snapshot_for_calls(tmp_path / "ids.json", calls)
    shape = snap.tools["get_weather"]
    assert shape.tool_call_id_format is ToolCallIdFormat.MIXED


# --------------------------------------------------------------------------- #
# m31: unknown top-level contract keys are rejected, not dropped                #
# --------------------------------------------------------------------------- #


def _contract(tmp_path: Path, body: str, name: str = "contract.yaml") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize("key", ["expect", "provider"])
def test_contract_unknown_top_level_key_is_rejected(tmp_path, key):
    contract = _contract(
        tmp_path,
        f"version: 1\nsuite: {SUITE}\nproviders:\n  deepseek: {{}}\n"
        f"{key}:\n  get_weather:\n    emitted: true\n",
    )
    with pytest.raises(ContractFileError, match=key):
        ContractFile.load(contract)


def test_contract_typo_expect_exits_2_without_pass(tmp_path):
    contract = _contract(
        tmp_path,
        f"version: 1\nsuite: {SUITE}\nproviders:\n  deepseek: {{}}\n"
        "expect:\n  get_weather:\n    arguments_encoding: object\n",
    )
    res = runner.invoke(
        app,
        [
            "run",
            "--contract",
            str(contract),
            "--base",
            "deepseek",
            "--base",
            "deepseek",
            "--from-fixtures",
        ],
    )
    assert res.exit_code == 2, res.output
    assert "expect" in res.stderr
    assert "PASS" not in res.output
    assert "Traceback" not in res.stderr


def test_contract_supported_top_level_keys_still_load(tmp_path):
    contract = _contract(
        tmp_path,
        f"version: 1\nsuite: {SUITE}\nproviders:\n  deepseek: {{}}\n"
        "expected:\n  get_weather:\n    arguments_encoding: json_string\n",
    )
    loaded = ContractFile.load(contract)
    assert loaded.expected_snapshot(suite_name="weather") is not None
    assert ContractFile.load(CONTRACT).expected is not None
