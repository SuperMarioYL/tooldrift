"""v0.7.0 regressions and release-surface checks.

* m24 — malformed/non-object ``function.arguments`` payloads keep an explicit
  invalid/non-object state instead of collapsing to an empty object, so a
  Python-repr string, a JSON array and a valid ``"{}"`` produce distinct
  fingerprints and diff as breaking drift.
* m25 — compare-table surfaces ``arg_nesting`` per-key rows so a type-only
  contract break is flagged instead of certified as agreement.
* m26 — snapshot/compare-table output writes are atomic: a failed write leaves
  the previous valid artifact byte-for-byte intact.
* m27 — a contract's relative ``suite:`` path resolves against the contract
  file's directory first, so a same-named suite in the invocation CWD cannot
  shadow it.
* m28 — malformed response bodies (missing/empty/falsy/typed-wrong ``choices``,
  non-list ``tool_calls``, HTTP 200 error envelopes) raise a clean ProbeError
  instead of producing an all-tools-unemitted snapshot or PASS.
* m29 — parallel calls to one tool normalize deterministically over every call
  in the bucket (sorted union arg_keys, mixed-state arg_nesting/encoding/id
  format) instead of reading only ``calls[0]``, so array order cannot change the
  shape and later-call drift is not hidden.
* m30 — contract-mode fixture replay honors an explicit contract provider
  ``model_id`` and refuses a mismatch with the fixture's recorded model.
* m31 — unknown top-level contract YAML keys (e.g. a misspelled ``expect:``)
  are rejected with a named error instead of being silently dropped into PASS.
"""

from __future__ import annotations

import json
import os
import resource
import socketserver
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import tooldrift
from tooldrift.cli import _acquire_snapshot, app
from tooldrift.contract import (
    ArgumentsEncoding,
    ContractSnapshot,
    ToolCallIdFormat,
    ToolCallShape,
)
from tooldrift.contract_file import ContractFile, ContractFileError
from tooldrift.diff import DeltaSeverity, diff
from tooldrift.probe import ProbeError, Suite, probe_from_fixture, probe_live
from tooldrift.providers import Provider
from tooldrift.table import compare_table

ROOT = Path(__file__).resolve().parent.parent
SUITE = ROOT / "examples" / "suite.weather.yaml"
CONTRACT = ROOT / "examples" / "contract.yaml"
DEEPSEEK_FIXTURE = ROOT / "tests" / "fixtures" / "deepseek_tool_calls.json"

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


# --------------------------------------------------------------------------- #
# m25: compare-table surfaces arg_nesting drift                                 #
# --------------------------------------------------------------------------- #


def _shape(**overrides: Any) -> ToolCallShape:
    defaults: dict[str, Any] = {
        "emitted": True,
        "arg_keys": [],
        "arg_nesting": {},
        "arguments_encoding": ArgumentsEncoding.JSON_STRING,
        "arguments_raw_shape": "object",
        "parallel_arity": 1,
        "tool_call_id_format": ToolCallIdFormat.OPENAI,
        "finish_reason": "tool_calls",
    }
    defaults.update(overrides)
    return ToolCallShape(**defaults)


def _snapshot(provider: str, shape: ToolCallShape) -> ContractSnapshot:
    return ContractSnapshot(
        provider=provider,
        model_id="m",
        suite="weather",
        tools={"get_weather": shape},
    )


def test_compare_table_flags_arg_nesting_type_only_drift():
    text_shape = _shape(arg_nesting={"location": "string", "unit": "string"})
    object_shape = _shape(arg_nesting={"location": "object", "unit": "integer"})
    a = _snapshot("deepseek", text_shape)
    b = _snapshot("qwen", object_shape)
    table = compare_table(
        {"deepseek": a, "qwen": b}, providers=["deepseek", "qwen"], suite_name="weather"
    )
    assert "**Δ arg_nesting:location**" in table
    assert "**Δ arg_nesting:unit**" in table
    assert "`string`" in table
    assert "`object`" in table
    assert "`integer`" in table
    all_agree = compare_table(
        {"deepseek": a, "qwen": a}, providers=["deepseek", "qwen"], suite_name="weather"
    )
    assert table != all_agree


def test_compare_table_arg_nesting_agree_and_absent_vs_present():
    base = _shape(arg_keys=["location"], arg_nesting={"location": "string"})
    a = _snapshot("deepseek", base)
    b = _snapshot("qwen", _shape(arg_keys=["location"], arg_nesting={"location": "string"}))
    agreed = compare_table(
        {"deepseek": a, "qwen": b}, providers=["deepseek", "qwen"], suite_name="weather"
    )
    assert "Δ arg_nesting" not in agreed

    extra = _snapshot(
        "qwen",
        _shape(arg_keys=["days", "location"], arg_nesting={"location": "string", "days": "integer"}),
    )
    drifted = compare_table(
        {"deepseek": a, "qwen": extra},
        providers=["deepseek", "qwen"],
        suite_name="weather",
    )
    assert "**Δ arg_nesting:days**" in drifted
    assert "**Δ arg_keys**" in drifted


# --------------------------------------------------------------------------- #
# m26: atomic snapshot / compare-table output writes                            #
# --------------------------------------------------------------------------- #


def _run_cli_with_file_limit(args: list[str], limit: int) -> subprocess.CompletedProcess:
    """Run the real CLI in a child process with RLIMIT_FSIZE = limit."""

    def _limit_file_size() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "tooldrift.cli", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        preexec_fn=_limit_file_size,
    )


def _prior_snapshot_json() -> str:
    return json.dumps(
        {
            "provider": "previous",
            "model_id": "deepseek-chat",
            "schema_version": 1,
            "suite": "weather",
            "tools": {},
        },
        sort_keys=True,
        indent=2,
    ) + "\n"


def test_snapshot_failed_write_preserves_prior_file(tmp_path):
    out = tmp_path / "out.json"
    prior = _prior_snapshot_json()
    out.write_text(prior, encoding="utf-8")

    result = _run_cli_with_file_limit(
        ["snapshot", "--provider", "deepseek", "--from-fixtures", "-q", "-o", str(out)],
        limit=100,
    )
    assert result.returncode == 2, result.stderr
    assert "error:" in result.stderr
    assert "could not write" in result.stderr
    assert out.read_text(encoding="utf-8") == prior
    assert json.loads(out.read_text(encoding="utf-8"))["provider"] == "previous"
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(f".{out.name}.")]
    assert leftovers == []


def test_compare_table_failed_write_preserves_prior_file(tmp_path):
    out = tmp_path / "out.md"
    prior = "# prior table\n| ok |\n"
    out.write_text(prior, encoding="utf-8")

    result = _run_cli_with_file_limit(
        ["compare-table", "--from-fixtures", "-o", str(out)], limit=100
    )
    assert result.returncode == 2, result.stderr
    assert "error:" in result.stderr
    assert "could not write" in result.stderr
    assert out.read_text(encoding="utf-8") == prior
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(f".{out.name}.")]
    assert leftovers == []


def test_atomic_write_replaces_destination_on_success(tmp_path):
    out = tmp_path / "out.json"
    out.write_text('{"provider": "stale"}', encoding="utf-8")
    res = runner.invoke(
        app,
        ["snapshot", "--provider", "deepseek", "--from-fixtures", "-q", "-o", str(out)],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(out.read_text(encoding="utf-8"))["provider"] == "deepseek"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(f".{out.name}.")] == []

    table = tmp_path / "out.md"
    table.write_text("stale", encoding="utf-8")
    res = runner.invoke(
        app,
        [
            "compare-table",
            "--provider",
            "deepseek",
            "--provider",
            "qwen",
            "--from-fixtures",
            "-o",
            str(table),
        ],
    )
    assert res.exit_code == 0, res.output
    content = table.read_text(encoding="utf-8")
    assert content.startswith("### ")
    assert "get_weather" in content
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(f".{table.name}.")] == []


def test_atomic_write_permission_failure_keeps_prior_file(tmp_path):
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    out = ro_dir / "out.json"
    prior = '{"provider": "previous"}'
    out.write_text(prior, encoding="utf-8")
    ro_dir.chmod(0o555)
    try:
        res = runner.invoke(
            app,
            ["snapshot", "--provider", "deepseek", "--from-fixtures", "-q", "-o", str(out)],
        )
        assert res.exit_code == 2, res.output
        assert "error:" in res.stderr
        assert "could not write" in res.stderr
        assert "Traceback" not in res.stderr
        assert out.read_text(encoding="utf-8") == prior
    finally:
        ro_dir.chmod(0o755)


# --------------------------------------------------------------------------- #
# m27: contract-relative suite path resolution                                  #
# --------------------------------------------------------------------------- #


def _write_suite(path: Path, name: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"name: {name}\nmessages:\n  - role: user\n    content: hi\ntools: []\n",
        encoding="utf-8",
    )
    return path


def _contract_for_suite(path: Path, suite_value: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"version: 1\nsuite: {suite_value}\nproviders:\n  deepseek: {{}}\n",
        encoding="utf-8",
    )
    return path


def test_contract_relative_suite_not_shadowed_by_cwd(tmp_path, monkeypatch):
    a_dir = tmp_path / "a"
    b_dir = tmp_path / "b"
    c_dir = tmp_path / "c"
    a_dir.mkdir()
    b_dir.mkdir()
    c_dir.mkdir()
    _write_suite(a_dir / "suite.yaml", "suite-a")
    _write_suite(b_dir / "suite.yaml", "suite-b")
    contract = _contract_for_suite(a_dir / "contract.yaml", "suite.yaml")

    for cwd in (b_dir, a_dir, c_dir):
        monkeypatch.chdir(cwd)
        res = runner.invoke(
            app,
            [
                "run",
                "--contract",
                str(contract),
                "--base",
                "deepseek",
                "--base",
                "qwen",
                "--from-fixtures",
                "--format",
                "json",
            ],
        )
        assert res.exit_code == 1, res.output
        payload = json.loads(res.stdout)
        assert payload["suite"] == "suite-a"


def test_contract_relative_suite_falls_back_to_cwd_when_absent(tmp_path, monkeypatch):
    contract_dir = tmp_path / "contracts"
    work_dir = tmp_path / "work"
    contract_dir.mkdir()
    work_dir.mkdir()
    contract = _contract_for_suite(contract_dir / "contract.yaml", "shared_suite.yaml")
    _write_suite(work_dir / "shared_suite.yaml", "suite-fallback")

    monkeypatch.chdir(work_dir)
    res = runner.invoke(
        app,
        [
            "run",
            "--contract",
            str(contract),
            "--base",
            "deepseek",
            "--base",
            "qwen",
            "--from-fixtures",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 1, res.output
    assert json.loads(res.stdout)["suite"] == "suite-fallback"


# --------------------------------------------------------------------------- #
# m28: malformed response bodies are clean ProbeErrors                          #
# --------------------------------------------------------------------------- #


_MALFORMED_BODIES = [
    ('{"error":{"message":"Invalid API key"}}', "no 'choices'"),
    ('{"choices":[]}', "empty 'choices' list"),
    ('{"choices":""}', "'choices' is str"),
    ('{"choices":{}}', "'choices' is dict"),
    ('{"choices":0}', "'choices' is int"),
    ('{"choices":false}', "'choices' is bool"),
    (
        '{"choices":[{"message":{"tool_calls":"oops"},"finish_reason":"tool_calls"}]}',
        "'tool_calls' is str",
    ),
]


@pytest.mark.parametrize("body,needle", _MALFORMED_BODIES)
def test_malformed_response_body_fixture_mode_exits_2(tmp_path, body, needle):
    fixture = tmp_path / "body.json"
    fixture.write_text(body, encoding="utf-8")
    out = tmp_path / "out.json"
    res = runner.invoke(
        app,
        [
            "snapshot",
            "--provider",
            "deepseek",
            "--from-fixtures",
            "--fixture",
            str(fixture),
            "-q",
            "-o",
            str(out),
        ],
    )
    assert res.exit_code == 2, res.output
    flat = " ".join(res.stderr.split())
    assert "error:" in flat
    assert needle in flat
    assert "Traceback" not in flat
    assert not out.exists()


@pytest.mark.parametrize("body,needle", _MALFORMED_BODIES)
def test_malformed_response_body_live_raises_probeerror(body, needle):
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=body.encode("utf-8"))
        )
    )
    provider = Provider(
        key="deepseek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
    )
    with pytest.raises(ProbeError) as exc:
        probe_live(provider, Suite.load(SUITE), api_key="k", client=client)
    assert needle in str(exc.value)


def test_pairwise_run_error_envelope_exits_2_without_pass(monkeypatch):
    class _LocalHTTPServer(ThreadingHTTPServer):
        def server_bind(self) -> None:
            # Skip HTTPServer's socket.getfqdn() reverse lookup, which can stall
            # for tens of seconds on machines without working reverse DNS.
            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = host
            self.server_port = port

    class ErrorEnvelopeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            payload = b'{"error":{"message":"Invalid API key"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    server = _LocalHTTPServer(("127.0.0.1", 0), ErrorEnvelopeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        res = runner.invoke(
            app,
            ["run", "--old", "deepseek", "--new", "qwen", "--base-url", base_url],
            env={"DEEPSEEK_API_KEY": "test-key", "DASHSCOPE_API_KEY": "test-key"},
        )
    finally:
        server.shutdown()
        server.server_close()
    assert res.exit_code == 2, res.output
    flat = " ".join((res.stderr or "").split())
    assert "error:" in flat
    assert "choices" in flat
    assert "PASS" not in res.output
    assert "Traceback" not in flat


@pytest.mark.parametrize(
    "message",
    [
        {"role": "assistant", "content": "Just text, no tool call."},
        {"role": "assistant", "content": "Just text, no tool call.", "tool_calls": None},
    ],
)
def test_valid_message_without_tool_calls_is_still_a_no_tool_observation(tmp_path, message):
    body = {
        "model": "deepseek-chat",
        "choices": [{"finish_reason": "stop", "message": message}],
    }
    fixture = tmp_path / "no_tools.json"
    fixture.write_text(json.dumps(body), encoding="utf-8")
    out = tmp_path / "out.json"
    res = runner.invoke(
        app,
        [
            "snapshot",
            "--provider",
            "deepseek",
            "--from-fixtures",
            "--fixture",
            str(fixture),
            "-q",
            "-o",
            str(out),
        ],
    )
    assert res.exit_code == 0, res.output
    tools = json.loads(out.read_text(encoding="utf-8"))["tools"]
    assert tools["get_weather"]["emitted"] is False
    assert tools["get_forecast"]["emitted"] is False


def test_valid_chat_completion_with_tool_calls_still_snapshots(tmp_path):
    fixture_body = json.loads(DEEPSEEK_FIXTURE.read_text(encoding="utf-8"))
    fixture = tmp_path / "valid.json"
    fixture.write_text(json.dumps(fixture_body), encoding="utf-8")
    out = tmp_path / "out.json"
    res = runner.invoke(
        app,
        [
            "snapshot",
            "--provider",
            "deepseek",
            "--from-fixtures",
            "--fixture",
            str(fixture),
            "-q",
            "-o",
            str(out),
        ],
    )
    assert res.exit_code == 0, res.output
    tools = json.loads(out.read_text(encoding="utf-8"))["tools"]
    assert tools["get_weather"]["emitted"] is True


# --------------------------------------------------------------------------- #
# m30: contract-mode fixture replay honors an explicit contract model_id         #
# --------------------------------------------------------------------------- #


def _model_contract(tmp_path: Path, model_line: str = "") -> Path:
    expected = (
        "expected:\n"
        "  get_weather:\n"
        "    emitted: true\n"
        "    arg_keys: [location, unit]\n"
        "    arg_nesting: {location: string, unit: string}\n"
        "    arguments_encoding: json_string\n"
        "    parallel_arity: 1\n"
        "    tool_call_id_format: openai\n"
        "    finish_reason: tool_calls\n"
        "  get_forecast:\n"
        "    emitted: true\n"
        "    arg_keys: [days, include, location, unit]\n"
        "    arg_nesting: {days: integer, include: object, location: string, unit: string}\n"
        "    arguments_encoding: json_string\n"
        "    parallel_arity: 1\n"
        "    tool_call_id_format: openai\n"
        "    finish_reason: tool_calls\n"
    )
    return _contract(
        tmp_path,
        f"version: 1\nsuite: {SUITE}\nproviders:\n  deepseek:\n{model_line}{expected}",
        name="model_contract.yaml",
    )


def test_contract_fixture_model_override_mismatch_is_refused(tmp_path):
    contract = _model_contract(tmp_path, "    model_id: deepseek-reasoner\n")
    res = runner.invoke(
        app,
        [
            "run",
            "--contract",
            str(contract),
            "--base",
            "deepseek",
            "--from-fixtures",
        ],
    )
    assert res.exit_code == 2, res.output
    flat = " ".join(res.stderr.split())
    assert "error:" in flat
    assert "recorded model 'deepseek-chat'" in flat
    assert "deepseek-reasoner" in flat
    assert "PASS" not in res.output
    assert "Traceback" not in flat


def test_acquire_snapshot_contract_fixture_mismatch_raises(tmp_path):
    contract = _model_contract(tmp_path, "    model_id: deepseek-reasoner\n")
    cf = ContractFile.load(contract)
    with pytest.raises(ProbeError, match="deepseek-reasoner"):
        _acquire_snapshot(
            "deepseek",
            Suite.load(SUITE),
            model_id=None,
            from_fixtures=True,
            contract=cf,
        )


@pytest.mark.parametrize("model_line", ["    model_id: deepseek-chat\n", ""])
def test_contract_fixture_compatible_or_unset_model_override_passes(tmp_path, model_line):
    contract = _model_contract(tmp_path, model_line)
    res = runner.invoke(
        app,
        [
            "run",
            "--contract",
            str(contract),
            "--base",
            "deepseek",
            "--from-fixtures",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["old_label"] == "deepseek/deepseek-chat"
    assert all(not t["fields"] and t["only_in"] is None for t in payload["tools"])


def test_contract_live_mode_still_uses_contract_model_id(tmp_path, monkeypatch):
    contract = _model_contract(tmp_path, "    model_id: deepseek-reasoner\n")
    cf = ContractFile.load(contract)
    captured: dict[str, Any] = {}

    def fake_probe_live(provider, suite, *, api_key, model_id=None, **_kwargs):
        captured["provider"] = provider
        captured["model_id"] = model_id
        raise ProbeError("stop after capture")

    monkeypatch.setattr("tooldrift.cli.probe_live", fake_probe_live)
    monkeypatch.setattr("tooldrift.cli.get_api_key", lambda provider, env: "key")
    with pytest.raises(ProbeError, match="stop after capture"):
        _acquire_snapshot(
            "deepseek",
            Suite.load(SUITE),
            model_id=None,
            from_fixtures=False,
            contract=cf,
        )
    from tooldrift.probe import build_request_body

    assert captured["provider"].default_model == "deepseek-reasoner"
    body = build_request_body(
        captured["provider"], Suite.load(SUITE), model_id=captured["model_id"]
    )
    assert body["model"] == "deepseek-reasoner"
