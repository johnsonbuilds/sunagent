"""Tool validation, normalization, and observation formatting.

Tool calls from untrusted LLM output are validated against tool schemas
before execution and conversation recording.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from agent_runtime.agent.runtime_message import runtime_user_message
from agent_runtime.agent.tool_call_wire import RUNTIME_CALL_KEYS, is_blank
from agent_runtime.tools.schema_gate import matches_type, nested_problem
from agent_runtime.trace import RunTrace


logger = logging.getLogger(__name__)


class ToolCallContractError(ValueError):
    """The provider broke the tool-call wire contract, not the model.

    A missing function object, a non-string argument payload, or a nameless
    call cannot be repaired by the model retrying: the runtime would receive
    the same shape again.  Distinct from the repairable validation errors
    (unknown tool, bad arguments), whose message is actionable for the model.
    """


@dataclass(frozen=True)
class ValidatedToolCall:
    """A tool call that is safe to pass to the executor.

    ``extras`` holds provider-specific per-call fields (e.g. Gemini's
    ``extra_content.google.thought_signature``) exactly as received. The
    runtime never reads them; they ride along so history can echo them back.
    """

    id: str
    name: str
    arguments: dict[str, Any]
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCallOutcome:
    """Validation verdict for one untrusted LLM tool call.

    ``validated`` and ``rejection`` are mutually exclusive: a call is
    either safe to execute or carries the reason it was rejected.
    """

    tool_call: Any
    validated: ValidatedToolCall | None
    rejection: Exception | None


def _schema_for_tool(schemas: list[dict[str, Any]], name: str) -> Mapping[str, Any] | None:
    for schema in schemas:
        function = schema.get("function")
        if isinstance(function, Mapping) and function.get("name") == name:
            return function
    return None


def available_tools_hint(schemas: list[dict[str, Any]]) -> str:
    """Factual one-line catalog of registered tools, built from schemas.

    Programmatic (never hand-written) so it cannot go stale when tools are
    added or renamed.  No similarity guessing: when the model names something
    unknown, only facts are offered and it re-routes itself.
    """
    parts: list[str] = []
    for schema in schemas:
        function = schema.get("function")
        if not isinstance(function, Mapping):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        description = function.get("description")
        summary = str(description).split(". ")[0].split("\n")[0].strip()
        parts.append(f"{name} ({summary})" if summary else name)
    return ", ".join(parts)


def _runtime_call_id() -> str:
    """A correlation id the runtime owns.

    ``tool_call_id`` is only an intra-request correlation key: the provider
    never validates it against ids it generated, and the model just echoes it
    back.  So a provider that omits it costs us nothing but a synthetic value.
    """
    return f"call_{uuid.uuid4().hex[:16]}"


def validate_tool_call(tool_call: Any, schemas: list[dict[str, Any]]) -> ValidatedToolCall:
    """Validate and normalize an untrusted LLM tool call."""
    if not isinstance(tool_call, Mapping):
        raise ToolCallContractError("tool call must be an object")

    function = tool_call.get("function")
    if not isinstance(function, Mapping):
        raise ToolCallContractError("function is required")

    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ToolCallContractError("tool name is required")
    # The name is the runtime's own identifier, so surrounding whitespace is
    # normalized away; the id stays verbatim because it is opaque.
    name = name.strip()

    schema = _schema_for_tool(schemas, name)
    if schema is None:
        raise ValueError(
            f"unknown tool: {name}. "
            f"Available tools: {available_tools_hint(schemas)}.")

    raw_arguments = function.get("arguments")
    if raw_arguments is None or raw_arguments == "":
        raw_arguments = "{}"
    if not isinstance(raw_arguments, str):
        raise ToolCallContractError("tool arguments must be a JSON string")
    try:
        arguments = json.loads(raw_arguments)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("tool arguments are malformed JSON") from exc
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be a JSON object")

    parameters = schema.get("parameters")
    if not isinstance(parameters, Mapping):
        parameters = {}
    properties = parameters.get("properties") or {}
    if not isinstance(properties, Mapping):
        properties = {}
    required = parameters.get("required") or []
    for field in required:
        if field not in arguments:
            raise ValueError(f"missing required argument: {field}")
    for field, value in arguments.items():
        definition = properties.get(field)
        if not isinstance(definition, Mapping):
            if not parameters.get("additionalProperties", True):
                allowed = ", ".join(sorted(properties.keys()))
                raise ValueError(
                    f"unexpected argument '{field}'; "
                    f"allowed arguments: {allowed}. "
                    f"Move '{field}' into the existing argument(s) "
                    "and resend the complete call."
                )
            continue
        expected = definition.get("type")
        if isinstance(expected, str) and not matches_type(value, expected):
            raise ValueError(f"argument '{field}' must be {expected}")

    # Constraints declared inside a schema (array items, nested objects) are
    # enforced here too, so a tool never re-implements its own schema.
    problem = nested_problem(arguments, parameters, name)
    if problem:
        raise ValueError(problem)

    # Synthesized last, once the call is known to be usable: an id invented for
    # a call that is then rejected would appear in no history and no trace.
    call_id = tool_call.get("id")
    if not isinstance(call_id, str) or not call_id.strip():
        # Filling this in is the runtime's job: the model cannot set it, so
        # asking it to retry would only loop.
        call_id = _runtime_call_id()
        logger.warning("tool.call.id_synthesized tool=%r call_id=%s",
                       name, call_id)

    return ValidatedToolCall(call_id, name, arguments,
                             _provider_extras(tool_call))


def _provider_extras(tool_call: Mapping[str, Any]) -> dict[str, Any]:
    """Provider-specific call fields, carried verbatim and never interpreted.

    Blank ones are dropped on this path too: a non-streamed response can carry
    ``"extra_content": ""`` just as a streamed chunk can, and echoing that
    back is worse than omitting it.
    """
    return {key: value for key, value in tool_call.items()
            if key not in RUNTIME_CALL_KEYS and not is_blank(value)}


def classify_tool_calls(tool_calls: list[Any],
                        schemas: list[dict[str, Any]]) -> list[ToolCallOutcome]:
    """Validate every tool call up front; nothing raises."""
    outcomes: list[ToolCallOutcome] = []
    for tool_call in tool_calls:
        try:
            validated = validate_tool_call(tool_call, schemas)
        except Exception as exc:
            outcomes.append(ToolCallOutcome(tool_call, None, exc))
        else:
            outcomes.append(ToolCallOutcome(tool_call, validated, None))
    return outcomes


def _canonical_tool_call(validated: ValidatedToolCall) -> dict[str, Any]:
    """Serialize a validated call so history only ever holds valid JSON."""
    call = {"id": validated.id, "type": "function",
            "function": {"name": validated.name,
                         "arguments": json.dumps(validated.arguments)}}
    call.update(validated.extras)
    return call


def canonical_tool_calls(outcomes: list[ToolCallOutcome]) -> list[dict[str, Any]]:
    """The tool calls allowed into the conversation history, canonicalized."""
    return [_canonical_tool_call(outcome.validated)
            for outcome in outcomes if outcome.validated is not None]


def tool_observation_message(call_id: str, content: str,
                              metadata: dict[str, Any] | None = None
                              ) -> dict[str, Any]:
    """Build the observation message for an executed tool call.

    ``call_id`` is the id the assistant message declared for this call — the
    validated one, which the runtime synthesizes when the provider sends none,
    so the pair always correlates.

    ``metadata`` carries programmatic side-channel data (e.g. a spill path);
    it never enters the model-facing ``content``.
    """
    message: dict[str, Any] = {"role": "tool", "tool_call_id": call_id,
                               "content": content}
    if metadata:
        message["metadata"] = metadata
    return message


def rejected_observation_content(tool_call: Any, observation: str) -> str:
    """Name the rejected tool so the model can retry the corrected call."""
    tool = tool_call_payload(tool_call).get("tool")
    name = tool if isinstance(tool, str) and tool else "an unknown tool"
    return f"Tool call to {name} was rejected and not executed. {observation}"


def rejected_observation_message(content: str, *,
                                 contract: bool = False) -> dict[str, Any]:
    """Build the observation message for a tool call rejected before execution.

    The rejected call never enters the conversation history, so the observation
    must be a user message: a ``role: "tool"`` message would reference a
    tool_call_id that no assistant message carries.  A repairable rejection
    asks for corrected arguments; a wire-contract violation is not the model's
    to repair, so it carries no retry instruction at all — telling the model to
    redo an unfixable call only loops until the fuse trips.
    """
    if contract:
        return runtime_user_message(
            f"{content} Dropped by the runtime: provider protocol violation.",
            kind="tool_rejection")
    return runtime_user_message(
        f"{content} Please retry with corrected arguments.",
        kind="tool_rejection")


def trace_tool_rejection(trace: RunTrace, iteration: int,
                          tool_meta: dict[str, Any], error: Exception) -> None:
    """Record a rejected tool call with the normal tool span lifecycle."""
    trace.emit("tool.start", iteration, **tool_meta)
    error_meta = dict(tool_meta, error=str(error),
                      error_kind="validation", duration_ms=0.0)
    trace.emit("tool.error", iteration, **error_meta)
    end_meta = dict(tool_meta, duration_ms=0.0, exec_ms=0.0,
                    status="error", error_kind="validation", exit_code=None,
                    edited_files=[])
    trace.emit("tool.end", iteration, **end_meta)


def tool_trace_metadata(tool_call: Any, *, call_id: str | None = None,
                         name: str | None = None) -> dict[str, Any]:
    """Return identifiers without copying the model's full tool payload.

    ``call_id``/``name`` override the raw payload so the trace reports the
    identifiers the runtime actually used (a synthesized id, a normalized
    name).
    """
    if not isinstance(tool_call, Mapping):
        return {}
    function = tool_call.get("function")
    raw_name = function.get("name") if isinstance(function, Mapping) else None
    return {
        "tool_call_id": call_id if call_id is not None else tool_call.get("id"),
        "tool": name if name is not None else _clean_name(raw_name),
    }


def _tail_text(text: Any, limit: int = 2000) -> str:
    """Return the trailing part of a tool result for user-facing events."""
    value = text if isinstance(text, str) else ("" if text is None else str(text))
    value = value.rstrip()
    if len(value) <= limit:
        return value
    return "..." + value[-limit:]


def _clean_name(name: Any) -> str | None:
    """A tool name without provider padding, or ``None`` when unusable."""
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def tool_call_payload(tool_call: Any, *,
                      name: str | None = None) -> dict[str, Any]:
    """Best-effort user-facing view of an untrusted tool call.

    ``name`` overrides the raw payload's tool name so a caller holding a
    validated call reports the runtime's normalized identifier; without one
    (a rejected call), the raw name is normalized the same way.
    """
    if not isinstance(tool_call, Mapping):
        return {"tool": name, "call_id": None, "arguments": str(tool_call)}
    function = tool_call.get("function")
    tool_name = raw_arguments = None
    if isinstance(function, Mapping):
        tool_name = function.get("name")
        raw_arguments = function.get("arguments")
    arguments: Any = raw_arguments
    if isinstance(raw_arguments, str) and raw_arguments:
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError:
            arguments = raw_arguments
    return {"tool": name if name is not None else _clean_name(tool_name),
            "call_id": tool_call.get("id"), "arguments": arguments}


_EDIT_TOOLS = frozenset({"write_file", "edit_file", "apply_patch"})


def error_kind(name: Any) -> str:
    """Classify a tool failure into a stable snake_case bucket."""
    if not isinstance(name, str) or not name.strip():
        return "unknown"
    text = name.strip()
    out: list[str] = []
    for index, char in enumerate(text):
        if char.isupper() and index and (text[index - 1].islower()
                                         or text[index - 1].isdigit()):
            out.append("_")
        out.append(char.lower())
    return "".join(out) or "unknown"


def tool_outcome_fields(result: Any, tool: str | None = None) -> dict[str, Any]:
    """Judge a tool *result*: a returned ``{"error": ...}`` is a failure.

    Shell and file tools report failures as data instead of raising, so the
    trace must read the result, not the exception.
    """
    status = "success"
    kind: str | None = None
    exit_code: int | None = None
    edited_files: list[str] = []
    if isinstance(result, Mapping):
        error = result.get("error")
        if isinstance(error, Mapping):
            status = "error"
            kind = error_kind(error.get("type")) or "tool_error"
        elif error:
            status = "error"
            kind = "tool_error"
        raw_exit = result.get("exit_code")
        if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
            exit_code = raw_exit
            if status == "success" and exit_code != 0:
                status = "error"
                kind = "exit_code"
        if status == "success" and tool in _EDIT_TOOLS:
            path = result.get("path")
            if isinstance(path, str) and path.strip():
                edited_files = [path.strip()]
    return {"status": status, "error_kind": kind, "exit_code": exit_code,
            "edited_files": edited_files}


def tool_result_summary(result: Any) -> dict[str, Any]:
    """Summarize a tool result for user-facing events."""
    if isinstance(result, Mapping) and "exit_code" in result and "stdout" in result:
        summary: dict[str, Any] = {
            "exit_code": result.get("exit_code"),
            "stdout_tail": _tail_text(result.get("stdout")),
            "stderr_tail": _tail_text(result.get("stderr")),
        }
        error = result.get("error")
        if isinstance(error, Mapping):
            summary["error"] = f"{error.get('type', 'Error')}: {error.get('message', '')}"
        return summary
    return {"result": _tail_text(result)}


__all__ = [
    "ToolCallContractError",
    "ToolCallOutcome",
    "ValidatedToolCall",
    "available_tools_hint",
    "canonical_tool_calls",
    "classify_tool_calls",
    "rejected_observation_content",
    "rejected_observation_message",
    "tool_call_payload",
    "tool_observation_message",
    "tool_outcome_fields",
    "error_kind",
    "tool_result_summary",
    "tool_trace_metadata",
    "trace_tool_rejection",
    "validate_tool_call",
]
