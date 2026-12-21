"""Normalized tool-call contract models.

The whole point of ToolDrift is to collapse each provider's idiosyncratic
``tool_calls`` payload into a small, comparable, *versioned* shape — the
:class:`ContractSnapshot`. Two snapshots taken against two providers (or two
model versions of one provider) can then be diffed field-by-field to decide
whether the tool-call contract is still *equivalent* across a swap.

Nothing here talks to the network. These are pure data models plus the
normalization helpers that turn a raw OpenAI-compatible ``tool_calls`` list
into a snapshot. Keeping this layer free of I/O is what makes the diff (m2)
a pure, unit-testable function.

Determinism matters: a snapshot is an artifact that gets committed, diffed in
CI, and pasted into READMEs, so :meth:`ContractSnapshot.to_json` always emits
sorted keys and a trailing newline. Re-serializing a snapshot is idempotent.
"""

from __future__ import annotations

import json
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

CONTRACT_SCHEMA_VERSION = 1


class ArgumentsEncoding(str, Enum):
    """How a provider delivers the ``arguments`` of a tool call.

    OpenAI's spec strings the arguments as a JSON-encoded ``str``; some
    providers instead inline a JSON ``object``. This single field is one of
    the most common silent drifts on a model swap, so it is first-class.

    Malformed or non-object payloads have their own explicit states rather than
    collapsing to an empty object: a Python-repr string (``invalid_json``), a
    JSON array / scalar, an inline non-object, or parallel calls that disagree
    (``mixed``) must stay distinguishable from a legitimate ``"{}"`` call and
    from one another.
    """

    OBJECT = "object"
    JSON_STRING = "json_string"
    ABSENT = "absent"
    INVALID_JSON = "invalid_json"
    NON_OBJECT_ARRAY = "non_object_array"
    NON_OBJECT_STRING = "non_object_string"
    NON_OBJECT_NUMBER = "non_object_number"
    NON_OBJECT_BOOLEAN = "non_object_boolean"
    NON_OBJECT_NULL = "non_object_null"
    MIXED = "mixed"


class ToolCallIdFormat(str, Enum):
    """Shape of the ``id`` a provider stamps on each tool call."""

    OPENAI = "openai"  # e.g. "call_" + 24 alphanumerics
    CUSTOM = "custom"  # present but not the OpenAI shape
    ABSENT = "absent"  # no id field at all
    MIXED = "mixed"  # parallel calls disagreed on the id shape


# Non-object JSON type -> the explicit encoding recorded for that payload kind.
_NON_OBJECT_ENCODINGS: dict[str, ArgumentsEncoding] = {
    "array": ArgumentsEncoding.NON_OBJECT_ARRAY,
    "string": ArgumentsEncoding.NON_OBJECT_STRING,
    "integer": ArgumentsEncoding.NON_OBJECT_NUMBER,
    "number": ArgumentsEncoding.NON_OBJECT_NUMBER,
    "boolean": ArgumentsEncoding.NON_OBJECT_BOOLEAN,
    "null": ArgumentsEncoding.NON_OBJECT_NULL,
}


# The JSON-type vocabulary used by ``arg_nesting``. A nested object collapses
# to the literal "object" (we record the *shape kind*, not the full subtree —
# that keeps the contract diff focused on the contract surface, not payload
# values). Arrays collapse to "array".
JSON_TYPES = ("string", "integer", "number", "boolean", "object", "array", "null")


class ToolCallShape(BaseModel):
    """Normalized shape of one tool's ``tool_calls`` output.

    This is the per-tool contract. Equivalence across providers is decided by
    comparing these fields (see :mod:`tooldrift.diff`, m2).
    """

    model_config = ConfigDict(extra="forbid")

    emitted: bool = Field(
        default=False,
        description="Whether the provider actually emitted a call to this tool for the suite prompt.",
    )
    arg_keys: list[str] = Field(
        default_factory=list,
        description="Sorted set of top-level argument keys the provider supplied.",
    )
    arg_nesting: dict[str, str] = Field(
        default_factory=dict,
        description="Per-argument JSON type/shape kind (string|integer|number|boolean|object|array|null).",
    )
    arguments_encoding: ArgumentsEncoding = Field(
        default=ArgumentsEncoding.ABSENT,
        description="Whether arguments arrived as a JSON string or an inline object.",
    )
    arguments_raw_shape: str = Field(
        default="",
        description=(
            "Raw container / parse-failure kind observed for the arguments payload "
            "(e.g. object, array, invalid_json, string)."
        ),
    )
    parallel_arity: int = Field(
        default=0,
        description="How many parallel calls to THIS tool appeared in the single turn.",
    )
    tool_call_id_format: ToolCallIdFormat = Field(
        default=ToolCallIdFormat.ABSENT,
        description="Shape of the tool_call id the provider stamped.",
    )
    finish_reason: str = Field(
        default="",
        description="The choice-level finish_reason that accompanied the call (e.g. 'tool_calls').",
    )

    def normalized(self) -> ToolCallShape:
        """Return a copy with deterministic ordering (sorted ``arg_keys``)."""
        return self.model_copy(update={"arg_keys": sorted(self.arg_keys)})


class ContractSnapshot(BaseModel):
    """A provider's full tool-call contract for one suite run.

    Serializes deterministically (sorted keys, trailing newline) so the file
    is diff-stable and safe to commit / regress in CI.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=CONTRACT_SCHEMA_VERSION)
    provider: str = Field(description="Provider key, e.g. 'deepseek'.")
    model_id: str = Field(description="Concrete model/version the contract is bound to.")
    suite: str = Field(default="", description="Name of the tool suite that produced this snapshot.")
    tools: dict[str, ToolCallShape] = Field(
        default_factory=dict,
        description="tool_name -> normalized ToolCallShape.",
    )

    # ----------------------------------------------------------------- io ---
    def to_json(self) -> str:
        """Serialize deterministically: sorted keys + trailing newline."""
        payload = self.model_dump(mode="json")
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> ContractSnapshot:
        """Inverse of :meth:`to_json`."""
        return cls.model_validate(json.loads(text))

    def with_normalized_tools(self) -> ContractSnapshot:
        """Return a copy whose every tool shape is normalized (sorted keys)."""
        return self.model_copy(
            update={"tools": {name: shape.normalized() for name, shape in self.tools.items()}}
        )


# --------------------------------------------------------------------------- #
# Normalization: raw OpenAI-compatible tool_calls  ->  ToolCallShape per tool  #
# --------------------------------------------------------------------------- #


def _json_type(value: Any) -> str:
    """Classify a decoded JSON value into the contract's type vocabulary."""
    if value is None:
        return "null"
    if isinstance(value, bool):  # bool before int — bool is a subclass of int
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "string"


def _decode_arguments(raw_arguments: Any) -> tuple[dict[str, Any], ArgumentsEncoding, str]:
    """Decode a tool call's ``arguments`` and record how it was encoded.

    Handles the two real-world cases ToolDrift exists to catch:

    * ``arguments`` is a JSON-encoded **string** (OpenAI canonical) ->
      :attr:`ArgumentsEncoding.JSON_STRING`.
    * ``arguments`` is already an inline **object** -> :attr:`ArgumentsEncoding.OBJECT`.

    Malformed and non-object payloads are NOT collapsed to an empty object:
    they keep a distinct encoding and a deterministic raw-shape kind so that a
    Python-repr string, a JSON array, a scalar and a valid ``"{}"`` all have
    different fingerprints and diff as breaking changes. Only a well-formed
    JSON object (or a legitimately absent payload) yields a non-empty mapping;
    broken payloads return ``{}`` with their explicit state.
    """
    if raw_arguments is None:
        return {}, ArgumentsEncoding.ABSENT, "absent"

    if isinstance(raw_arguments, dict):
        return raw_arguments, ArgumentsEncoding.OBJECT, "object"

    if isinstance(raw_arguments, str):
        if not raw_arguments.strip():
            # Preserve the pre-v0.7.0 treatment of an empty string as an empty
            # JSON-encoded object rather than reclassifying it as malformed.
            return {}, ArgumentsEncoding.JSON_STRING, "object"
        try:
            decoded = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return {}, ArgumentsEncoding.INVALID_JSON, "invalid_json"
        if isinstance(decoded, dict):
            return decoded, ArgumentsEncoding.JSON_STRING, "object"
        kind = _json_type(decoded)
        return {}, _NON_OBJECT_ENCODINGS[kind], kind

    # Inline non-object payload (array, scalar) — record its raw kind instead
    # of mislabeling it as an empty inline object.
    kind = _json_type(raw_arguments)
    return {}, _NON_OBJECT_ENCODINGS[kind], kind


def _classify_id(call_id: Any) -> ToolCallIdFormat:
    """Classify the ``id`` a provider stamped on a tool call."""
    if call_id is None or call_id == "":
        return ToolCallIdFormat.ABSENT
    if isinstance(call_id, str) and call_id.startswith("call_") and len(call_id) >= 8:
        return ToolCallIdFormat.OPENAI
    return ToolCallIdFormat.CUSTOM


def _collapse_text(values: list[str]) -> str:
    """Deterministically collapse per-call strings; disagreement gets a marker."""
    unique = sorted(set(values))
    if len(unique) == 1:
        return unique[0]
    return "mixed(" + ",".join(unique) + ")"


def _collapse_encoding(values: list[ArgumentsEncoding]) -> ArgumentsEncoding:
    """Shared encoding when every call agrees, explicit MIXED otherwise."""
    first = values[0]
    return first if all(v is first for v in values) else ArgumentsEncoding.MIXED


def _collapse_id_format(values: list[ToolCallIdFormat]) -> ToolCallIdFormat:
    """Shared id format when every call agrees, explicit MIXED otherwise."""
    first = values[0]
    return first if all(v is first for v in values) else ToolCallIdFormat.MIXED


def shape_from_tool_calls(
    tool_calls: list[dict[str, Any]],
    finish_reason: str,
    *,
    known_tools: list[str] | None = None,
) -> dict[str, ToolCallShape]:
    """Normalize a raw OpenAI-compatible ``tool_calls`` list into per-tool shapes.

    ``tool_calls`` is the list under ``choice.message.tool_calls`` of a
    non-streaming /chat/completions response. Each element looks like::

        {"id": "call_abc", "type": "function",
         "function": {"name": "get_weather", "arguments": "{\\"location\\": ...}"}}

    ``known_tools`` (the suite's declared tool names) lets us emit an
    ``emitted=False`` shape for tools the provider *didn't* call, so a snapshot
    always covers the whole suite surface — "it stopped emitting this tool" is
    itself a drift worth flagging.
    """
    shapes: dict[str, ToolCallShape] = {}

    # Bucket raw calls by tool name so parallel_arity is a real count.
    # Non-mapping entries are skipped (consistent with the no-name tolerance
    # below) instead of crashing on `.get`.
    by_tool: dict[str, list[dict[str, Any]]] = {}
    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = fn.get("name")
        if not name:
            continue
        by_tool.setdefault(name, []).append(call)

    for name in sorted(by_tool):
        calls = by_tool[name]
        decoded_calls: list[dict[str, Any]] = []
        encodings: list[ArgumentsEncoding] = []
        raw_shapes: list[str] = []
        id_formats: list[ToolCallIdFormat] = []
        for call in calls:
            fn = call.get("function") or {}
            decoded_args, encoding, raw_shape = _decode_arguments(fn.get("arguments"))
            decoded_calls.append(decoded_args)
            encodings.append(encoding)
            raw_shapes.append(raw_shape)
            id_formats.append(_classify_id(call.get("id")))

        # Aggregate deterministically over EVERY call in the bucket (never
        # calls[0]), so array order cannot change the normalized shape and
        # drift in a later parallel call is not hidden.
        arg_keys = sorted({key for decoded in decoded_calls for key in decoded})
        arg_nesting: dict[str, str] = {}
        for key in arg_keys:
            types = [
                _json_type(decoded[key]) if key in decoded else "absent"
                for decoded in decoded_calls
            ]
            arg_nesting[key] = _collapse_text(types)

        shapes[name] = ToolCallShape(
            emitted=True,
            arg_keys=arg_keys,
            arg_nesting=arg_nesting,
            arguments_encoding=_collapse_encoding(encodings),
            arguments_raw_shape=_collapse_text(raw_shapes),
            parallel_arity=len(calls),
            tool_call_id_format=_collapse_id_format(id_formats),
            finish_reason=finish_reason,
        )

    # Cover suite tools the provider never called.
    for name in known_tools or []:
        shapes.setdefault(
            name,
            ToolCallShape(emitted=False, finish_reason=finish_reason),
        )

    return shapes
