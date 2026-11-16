"""Tests for the request overrides the gateway applies before generation."""

from __future__ import annotations

from typing import Any

import orjson

from app.chat_payload import apply_chat_payload_overrides, payload_overrides

TOOLS = [{"type": "function", "function": {"name": "check_address", "parameters": {"type": "object"}}}]


def shape(payload: dict[str, Any], **settings: Any) -> Any:
    """Shape a payload with every override off unless a test turns it on."""

    defaults: dict[str, Any] = {
        "forced_max_completion_tokens": None,
        "forced_thinking_disabled": False,
        "enable_sampling_fallback_override": False,
        "force_stream_usage": False,
        "tools_max_frequency_penalty": None,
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
               "chat_template_kwargs": {"enable_thinking": False}}
    shaped = shape(payload, forced_max_completion_tokens=256, forced_thinking_disabled=True)

    assert shaped.overridden is None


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
