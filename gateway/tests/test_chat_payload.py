"""Tests for the request overrides the gateway applies before generation."""

from __future__ import annotations

from typing import Any

import orjson

from app.chat_payload import (
    apply_chat_payload_overrides,
    apply_generic_payload_overrides,
    payload_overrides,
)

THINKING_OFF = {
    "enable_thinking": False,
    "thinking": False,
    "reasoning": False,
    "reasoning_effort": "off",
}
TOOLS = [{"type": "function", "function": {"name": "check_address", "parameters": {"type": "object"}}}]


def shape(payload: dict[str, Any], **settings: Any) -> Any:
    """Shape a payload with every override off unless a test turns it on."""

    defaults: dict[str, Any] = {
        "forced_max_completion_tokens": None,
        "forced_thinking_disabled": False,
        "enable_sampling_fallback_override": False,
        "force_stream_usage": False,
        "tools_max_frequency_penalty": None,
        "allowed_reasoning_efforts": False,
        "disabled_reasoning_effort": "off",
    }
    defaults.update(settings)

    return apply_chat_payload_overrides(payload, **defaults)


def test_untouched_request_has_no_overrides() -> None:
    """Nothing configured, nothing changed, nothing recorded."""

    payload = {"model": "m", "messages": [], "frequency_penalty": 1.0, "tools": TOOLS}
    shaped = shape(payload)

    assert shaped.overridden is None
    assert shaped.payload == payload


def test_frequency_penalty_is_capped_on_tool_requests() -> None:
    """A tool request above the cap goes out at the cap; the original is kept."""

    payload = {"model": "m", "messages": [], "tools": TOOLS, "frequency_penalty": 1.0}
    shaped = shape(payload, tools_max_frequency_penalty=0.3)

    assert shaped.payload["frequency_penalty"] == 0.3
    assert orjson.loads(shaped.raw_body)["frequency_penalty"] == 0.3
    assert shaped.overridden == {"received": {"frequency_penalty": 1.0}}
    assert payload["frequency_penalty"] == 1.0


def test_frequency_penalty_cap_leaves_other_requests_alone() -> None:
    """Plain answers, empty tool lists and values under the cap are not touched."""

    plain = {"model": "m", "messages": [], "frequency_penalty": 1.0}
    empty_tools = {**plain, "tools": []}
    under_cap = {"model": "m", "messages": [], "tools": TOOLS, "frequency_penalty": 0.2}
    absent = {"model": "m", "messages": [], "tools": TOOLS}

    for payload in (plain, empty_tools, under_cap, absent):
        shaped = shape(payload, tools_max_frequency_penalty=0.3)

        assert shaped.payload == payload
        assert shaped.overridden is None


def test_forced_fields_are_recorded_as_changed_removed_and_added() -> None:
    """Every forced rewrite shows up, so the client's request can be restored."""

    payload = {
        "model": "m",
        "messages": [],
        "stream": True,
        "max_tokens": 1024,
        "chat_template_kwargs": {"enable_thinking": True},
    }
    shaped = shape(
        payload,
        forced_max_completion_tokens=256,
        forced_thinking_disabled=True,
        force_stream_usage=True,
    )

    assert shaped.overridden == {
        "received": {
            "max_tokens": 1024,
            "chat_template_kwargs": {"enable_thinking": True},
        },
        "added": ["max_completion_tokens", "stream_options"],
    }


def test_override_that_changes_nothing_is_not_recorded() -> None:
    """Forcing a value the client already sent is not an override."""

    payload = {"model": "m", "messages": [], "max_completion_tokens": 256,
               "chat_template_kwargs": dict(THINKING_OFF)}
    shaped = shape(payload, forced_max_completion_tokens=256, forced_thinking_disabled=True)

    assert shaped.overridden is None


def test_forced_thinking_off_sends_every_knob() -> None:
    """All four keys go out together, so each model family finds its own."""

    shaped = shape({"model": "m", "messages": []}, forced_thinking_disabled=True)

    assert shaped.payload["chat_template_kwargs"] == THINKING_OFF
    assert orjson.loads(shaped.raw_body)["chat_template_kwargs"] == THINKING_OFF
    assert shaped.overridden == {"added": ["chat_template_kwargs"]}


def test_forced_thinking_off_overwrites_client_knobs_and_keeps_the_rest() -> None:
    """A client cannot switch thinking back on through any alias or effort."""

    payload = {
        "model": "m",
        "messages": [],
        "reasoning_effort": "high",
        "chat_template_kwargs": {"thinking": True, "reasoning_effort": "xhigh", "custom": 1},
    }
    shaped = shape(payload, forced_thinking_disabled=True)

    assert "reasoning_effort" not in shaped.payload
    assert shaped.payload["chat_template_kwargs"] == {"custom": 1, **THINKING_OFF}
    assert shaped.overridden == {
        "received": {
            "reasoning_effort": "high",
            "chat_template_kwargs": payload["chat_template_kwargs"],
        },
    }
    assert payload["chat_template_kwargs"]["thinking"] is True


def test_disabled_reasoning_effort_name_is_configurable() -> None:
    """The effort name for "off" follows the setting; empty leaves the key out."""

    named = shape({"model": "m", "messages": []}, forced_thinking_disabled=True,
                  disabled_reasoning_effort="none")
    empty = shape({"model": "m", "messages": []}, forced_thinking_disabled=True,
                  disabled_reasoning_effort="")

    assert named.payload["chat_template_kwargs"]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in empty.payload["chat_template_kwargs"]
    assert empty.payload["chat_template_kwargs"]["enable_thinking"] is False


def test_allowed_client_reasoning_effort_goes_out_alone() -> None:
    """With efforts allowed, a client effort passes and no thinking flag is added."""

    top_level = {"model": "m", "messages": [], "reasoning_effort": "high"}
    in_kwargs = {"model": "m", "messages": [], "chat_template_kwargs": {"reasoning_effort": "low"}}

    for payload in (top_level, in_kwargs):
        shaped = shape(payload, forced_thinking_disabled=True, allowed_reasoning_efforts=True)

        assert shaped.payload == payload
        assert shaped.overridden is None


def test_allowed_efforts_still_disable_thinking_without_a_client_effort() -> None:
    """No effort from the client (or a null one) means thinking is turned off."""

    absent = {"model": "m", "messages": [], "chat_template_kwargs": {"enable_thinking": True}}
    null = {"model": "m", "messages": [], "reasoning_effort": None}

    for payload in (absent, null):
        shaped = shape(payload, forced_thinking_disabled=True, allowed_reasoning_efforts=True)

        assert shaped.payload["chat_template_kwargs"] == THINKING_OFF
        assert "reasoning_effort" not in shaped.payload


def test_allowed_efforts_do_nothing_without_forced_thinking_off() -> None:
    """Thinking control is off: the gateway leaves every knob to the client."""

    payload = {"model": "m", "messages": [], "chat_template_kwargs": {"thinking": True}}
    shaped = shape(payload, allowed_reasoning_efforts=True)

    assert shaped.payload == payload
    assert shaped.overridden is None


def test_generic_routes_follow_the_same_thinking_policy() -> None:
    """Non-chat routes get the same four keys and honour an allowed client effort."""

    patched, raw_body, _ = apply_generic_payload_overrides(
        {"model": "m", "prompt": "hi", "reasoning_effort": "high"},
        forced_thinking_disabled=True,
    )
    allowed, _, _ = apply_generic_payload_overrides(
        {"model": "m", "prompt": "hi", "reasoning_effort": "high"},
        forced_thinking_disabled=True,
        allowed_reasoning_efforts=True,
    )

    assert patched["chat_template_kwargs"] == THINKING_OFF
    assert "reasoning_effort" not in orjson.loads(raw_body)
    assert allowed == {"model": "m", "prompt": "hi", "reasoning_effort": "high"}


def test_sent_body_keeps_the_client_key_order() -> None:
    """The forwarded body is the client's, field order included."""

    payload = {"tools": TOOLS, "model": "m", "frequency_penalty": 1.0, "messages": []}
    shaped = shape(payload, tools_max_frequency_penalty=0.0)

    assert list(orjson.loads(shaped.raw_body)) == ["tools", "model", "frequency_penalty", "messages"]


def test_payload_overrides_restores_the_received_request() -> None:
    """Sent payload plus overrides gives back exactly what the client sent."""

    received = {"model": "m", "max_tokens": 10, "frequency_penalty": 1.0}
    sent = {"model": "m", "frequency_penalty": 0.3, "max_completion_tokens": 256}
    overrides = payload_overrides(received, sent)

    restored = {key: value for key, value in sent.items() if key not in overrides["added"]}
    restored.update(overrides["received"])

    assert restored == received
