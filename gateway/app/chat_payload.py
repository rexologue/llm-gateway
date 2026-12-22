"""Shaping and reading of OpenAI-compatible chat request payloads.

Everything here is about the request body the gateway forwards: the overrides
it applies before generation, and the bounded values telemetry reads back out
of it. Response and header concerns live in ``http_utils``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from typing import Any

import orjson

MAX_MODEL_LABEL_LENGTH = 128
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
DEFAULT_DISABLED_REASONING_EFFORT = "off"


@dataclass(frozen=True, slots=True)
class SamplingFallbackRule:
    """Validation rule and fallback value for one supported sampling parameter."""

    name: str
    fallback: float | int | None
    accepted_type: type
    minimum: float | int | None = None
    maximum: float | int | None = None
    minimum_inclusive: bool = True
    maximum_inclusive: bool = True


# Sampling fallback policy.
#
# The gateway only rewrites values that are clearly invalid for vLLM/SGLang
# OpenAI-compatible generation requests. Keep every supported parameter, range,
# and fallback in this table so the operational policy is visible in one place.
SAMPLING_FALLBACK_RULES = (
    SamplingFallbackRule(
        name="temperature",
        accepted_type=float,
        minimum=0.0,
        fallback=0.3,
    ),
    SamplingFallbackRule(
        name="top_p",
        accepted_type=float,
        minimum=0.0,
        maximum=1.0,
        minimum_inclusive=False,
        fallback=1.0,
    ),
    SamplingFallbackRule(
        name="min_p",
        accepted_type=float,
        minimum=0.0,
        maximum=1.0,
        fallback=0.0,
    ),
    SamplingFallbackRule(
        name="presence_penalty",
        accepted_type=float,
        minimum=-2.0,
        maximum=2.0,
        fallback=0.0,
    ),
    SamplingFallbackRule(
        name="frequency_penalty",
        accepted_type=float,
        minimum=-2.0,
        maximum=2.0,
        fallback=0.0,
    ),
    SamplingFallbackRule(
        name="seed",
        accepted_type=int,
        minimum=INT64_MIN,
        maximum=INT64_MAX,
        fallback=None,
    ),
)


###################
# PAYLOAD SHAPING #
###################


def encode_payload(payload: dict[str, Any]) -> tuple[bytes, str]:
    """Serialize a JSON object payload into bytes and decoded text."""

    raw_body = orjson.dumps(payload)
    decoded_body = raw_body.decode("utf-8")

    return raw_body, decoded_body


@dataclass(frozen=True, slots=True)
class ShapedChatRequest:
    """A chat request after the gateway applied its configured overrides."""

    payload: dict[str, Any]
    raw_body: bytes
    decoded_body: str
    fallback_params: dict[str, Any] | None = None
    usage_forced: bool = False
    overridden: dict[str, Any] | None = None


def apply_chat_payload_overrides(
    payload: dict[str, Any],
    *,
    forced_max_completion_tokens: int | None,
    forced_thinking_disabled: bool,
    enable_sampling_fallback_override: bool,
    force_stream_usage: bool = False,
    tools_max_frequency_penalty: float | None = None,
    allowed_reasoning_efforts: bool = False,
    disabled_reasoning_effort: str = DEFAULT_DISABLED_REASONING_EFFORT,
) -> ShapedChatRequest:
    """Apply configured overrides before sending a chat request to the backend."""

    patched = dict(payload)
    fallback_params = None

    if forced_max_completion_tokens is not None:
        patched["max_completion_tokens"] = forced_max_completion_tokens
        patched.pop("max_tokens", None)

    if forced_thinking_disabled:
        disable_thinking(
            patched,
            allowed_reasoning_efforts=allowed_reasoning_efforts,
            disabled_reasoning_effort=disabled_reasoning_effort,
        )

    if enable_sampling_fallback_override:
        fallback_params = apply_sampling_fallback_overrides(patched)

    if tools_max_frequency_penalty is not None:
        cap_tools_frequency_penalty(patched, tools_max_frequency_penalty)

    usage_forced = force_stream_usage and request_stream_usage(patched)
    raw_body, decoded_body = encode_payload(patched)

    return ShapedChatRequest(
        payload=patched,
        raw_body=raw_body,
        decoded_body=decoded_body,
        fallback_params=fallback_params,
        usage_forced=usage_forced,
        overridden=payload_overrides(payload, patched),
    )


def cap_tools_frequency_penalty(payload: dict[str, Any], cap: float) -> None:
    """Lower ``frequency_penalty`` to ``cap`` on requests that declare tools.

    The penalty counts every token already generated in this answer, including
    the markup of a tool call. By the last argument the closing tag has been
    written once per earlier argument and is penalized accordingly, so with a
    high penalty the model keeps writing a free-text argument instead of
    closing it, and the call is cut off at the token limit. Plain answers are
    left alone: there the penalty does what the client wants.
    """

    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        return

    value = payload.get("frequency_penalty")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return

    if value > cap:
        payload["frequency_penalty"] = cap


def payload_overrides(
    received: Mapping[str, Any],
    sent: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return what the gateway changed between the received and sent payloads.

    ``received`` maps every top-level field the gateway changed or removed to
    the client's value; ``added`` lists the fields the gateway introduced.
    Together with the sent payload this restores the client's request.
    """

    changed = {
        key: value
        for key, value in received.items()
        if key not in sent or sent[key] != value
    }
    added = [key for key in sent if key not in received]

    if not changed and not added:
        return None

    overrides: dict[str, Any] = {}
    if changed:
        overrides["received"] = changed
    if added:
        overrides["added"] = added

    return overrides


def request_stream_usage(payload: dict[str, Any]) -> bool:
    """Ask the backend for stream usage and report whether the caller had not.

    The transcript records the token usage of every turn, and in a stream the
    backend only reports it when asked. The caller who never asked must not
    suddenly receive that extra event, so the flag returned here tells the
    relay to withhold it.
    """

    if not payload.get("stream"):
        return False

    stream_options = payload.get("stream_options")
    stream_options = dict(stream_options) if isinstance(stream_options, dict) else {}
    already_requested = stream_options.get("include_usage") is True

    stream_options["include_usage"] = True
    payload["stream_options"] = stream_options

    return not already_requested


def apply_generic_payload_overrides(
    payload: dict[str, Any],
    *,
    forced_thinking_disabled: bool,
    allowed_reasoning_efforts: bool = False,
    disabled_reasoning_effort: str = DEFAULT_DISABLED_REASONING_EFFORT,
) -> tuple[dict[str, Any], bytes, str]:
    """Apply configured overrides before sending a non-chat request to the backend."""

    patched = dict(payload)

    if forced_thinking_disabled:
        disable_thinking(
            patched,
            allowed_reasoning_efforts=allowed_reasoning_efforts,
            disabled_reasoning_effort=disabled_reasoning_effort,
        )

    raw_body, decoded_body = encode_payload(patched)

    return patched, raw_body, decoded_body


def disable_thinking(
    payload: dict[str, Any],
    *,
    allowed_reasoning_efforts: bool = False,
    disabled_reasoning_effort: str = DEFAULT_DISABLED_REASONING_EFFORT,
) -> None:
    """Turn thinking off with every chat-template knob the served models read.

    Each model family listens to its own key, and a template ignores the keys
    it does not know, so all of them go out together:

    - ``enable_thinking``: Qwen3/Qwen3.5, Gemma4 and most templates;
    - ``thinking``: its alias in the Qwen4 renderer, which overwrites
      ``enable_thinking`` when present, so a client could switch thinking back
      on through it;
    - ``reasoning``: GigaChat4;
    - ``reasoning_effort``: Qwen4 and other effort-driven models, set to
      ``disabled_reasoning_effort`` (``off`` for Qwen4). Empty leaves the key
      out, for models that reject an effort name they do not know.

    A top-level ``reasoning_effort`` is dropped: vLLM passes it to the template
    as well, and it would bring thinking back.

    With ``allowed_reasoning_efforts`` a client that sets ``reasoning_effort``
    (top level or in ``chat_template_kwargs``) chose how much to think, and its
    request goes out as is. Adding ``enable_thinking=false`` next to that
    effort would make Qwen4 reject the request as conflicting.
    """

    chat_template_kwargs = payload.get("chat_template_kwargs")
    if not isinstance(chat_template_kwargs, dict):
        chat_template_kwargs = {}

    if allowed_reasoning_efforts and client_sets_reasoning_effort(
        payload, chat_template_kwargs
    ):
        return

    payload.pop("reasoning_effort", None)

    forced: dict[str, Any] = {
        "enable_thinking": False,
        "thinking": False,
        "reasoning": False,
    }
    if disabled_reasoning_effort:
        forced["reasoning_effort"] = disabled_reasoning_effort

    payload["chat_template_kwargs"] = {**chat_template_kwargs, **forced}


def client_sets_reasoning_effort(
    payload: Mapping[str, Any],
    chat_template_kwargs: Mapping[str, Any],
) -> bool:
    """Return whether the client asked for a reasoning effort of its own."""

    return (
        payload.get("reasoning_effort") is not None
        or chat_template_kwargs.get("reasoning_effort") is not None
    )


def apply_sampling_fallback_overrides(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Replace invalid sampling values and return the original bad values."""

    fallback_params: dict[str, Any] = {}

    for rule in SAMPLING_FALLBACK_RULES:
        if rule.name not in payload:
            continue

        value = payload[rule.name]
        reason = sampling_value_invalid_reason(value, rule)
        if reason is None:
            continue

        fallback_params[rule.name] = {
            "received": value,
            "fallback": rule.fallback,
            "reason": reason,
        }

        if rule.fallback is None:
            payload.pop(rule.name, None)
        else:
            payload[rule.name] = rule.fallback

    return fallback_params or None


def sampling_value_invalid_reason(
    value: Any,
    rule: SamplingFallbackRule,
) -> str | None:
    """Return why a sampling value is invalid, or None when it is acceptable."""

    if rule.accepted_type is float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return "invalid_type"

        numeric_value = float(value)
        if not isfinite(numeric_value):
            return "not_finite"

        return sampling_range_invalid_reason(numeric_value, rule)

    if rule.accepted_type is int:
        if isinstance(value, bool) or not isinstance(value, int):
            return "invalid_type"

        return sampling_range_invalid_reason(value, rule)

    return None


def sampling_range_invalid_reason(
    value: float | int,
    rule: SamplingFallbackRule,
) -> str | None:
    """Return whether a numeric sampling value violates the configured range."""

    if rule.minimum is not None:
        if rule.minimum_inclusive and value < rule.minimum:
            return "below_minimum"

        if not rule.minimum_inclusive and value <= rule.minimum:
            return "below_or_equal_minimum"

    if rule.maximum is not None:
        if rule.maximum_inclusive and value > rule.maximum:
            return "above_maximum"

        if not rule.maximum_inclusive and value >= rule.maximum:
            return "above_or_equal_maximum"

    return None


###################
# PAYLOAD GETTERS #
###################


def model_label(payload: Mapping[str, Any] | None) -> str:
    """Return a bounded model label for metrics and traces."""

    model = payload.get("model") if payload is not None else None

    if not isinstance(model, str):
        return "unknown"

    model = model.strip()

    if not model or len(model) > MAX_MODEL_LABEL_LENGTH:
        return "unknown"

    return model


def message_count(payload: Mapping[str, Any] | None) -> int | None:
    """Return the chat message count when the payload has a messages array."""

    messages = payload.get("messages") if payload is not None else None

    return len(messages) if isinstance(messages, list) else None


def max_completion_tokens(payload: Mapping[str, Any] | None) -> int | None:
    """Return the requested max completion token limit when present."""

    if payload is None:
        return None

    value = payload.get("max_completion_tokens", payload.get("max_tokens"))

    if isinstance(value, int):
        return value

    return None
