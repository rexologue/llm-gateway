"""Tests for the backend route allowlist and the engine key the gateway adds.

The gateway once glued the caller's path onto the backend URL, and httpx
resolved ``..`` in it, so ``/v1/../scale_elastic_ep`` reached the engine's admin
API. These tests pin the replacement: exact allowlisted paths only, the backend
URL built from the allowlist, and the engine key set by the gateway alone.
"""

from __future__ import annotations

import httpx
import pytest

from app.backend import OpenAICompatibleBackend
from app.proxy_routes import (
    DEFAULT_PROXY_ROUTES,
    REJECT_METHOD_NOT_ALLOWED,
    REJECT_UNKNOWN_ROUTE,
    parse_proxy_routes,
    resolve_proxy_route,
)

# Paths sent at the production gateway on 2026-11-14, plus the obvious
# variants of the allowlisted routes themselves.
HOSTILE_PATHS = [
    "/v1/../scale_elastic_ep",
    "/v1/../invocations",
    "/v1/../tokenize",
    "/v1/../v1/models",
    "/v1/../../openapi.json",
    "/v1/..%2f..%2f..%2fopenapi.json",
    "/v1/../../......../etc/passwd",
    "/v1/http://analysers-service:8080/openapi.json",
    "/v1//analysers-service:8080/openapi.json",
    "/v1/@127.0.0.1:7070/openapi.json",
    "/v1/..;.//analysers-service:8080/openapi.json",
    "/v1/load_lora_adapter",
    "/v1/completions",
    "/scale_elastic_ep",
    "/sleep",
    "/v1/models/",
    "//tokenize",
    "/tokenize/",
    "/TOKENIZE",
    "/v1/models/../models",
]


def test_defaults_apply_when_setting_is_absent() -> None:
    assert parse_proxy_routes(None) == DEFAULT_PROXY_ROUTES
    assert "/tokenize" in DEFAULT_PROXY_ROUTES


def test_empty_setting_disables_generic_routes() -> None:
    assert parse_proxy_routes("") == ()
    assert parse_proxy_routes(" , ") == ()


def test_setting_is_trimmed_and_deduplicated() -> None:
    assert parse_proxy_routes(" /v1/models , /tokenize,/v1/models ") == (
        "/v1/models",
        "/tokenize",
    )


@pytest.mark.parametrize(
    "raw",
    [
        "v1/models",
        "/",
        "/v1/../load",
        "//tokenize",
        "/v1/{full_path:path}",
        "/v1/models?x=1",
        "/v1/%2e%2e/load",
        "http://vllm:8000/load",
        "/v1\\models",
    ],
)
def test_setting_rejects_routes_that_could_reopen_traversal(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_proxy_routes(raw)


@pytest.mark.parametrize("path", HOSTILE_PATHS)
def test_paths_off_the_allowlist_are_rejected(path: str) -> None:
    decision = resolve_proxy_route(path, "GET", DEFAULT_PROXY_ROUTES)

    assert decision.route is None
    assert decision.status_code == 404
    assert decision.reason == REJECT_UNKNOWN_ROUTE


@pytest.mark.parametrize(
    ("path", "method"),
    [("/v1/models", "GET"), ("/tokenize", "POST"), ("/detokenize", "post")],
)
def test_allowlisted_paths_are_proxied_as_is(path: str, method: str) -> None:
    decision = resolve_proxy_route(path, method, DEFAULT_PROXY_ROUTES)

    assert decision.route == path
    assert decision.reason is None


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
def test_other_methods_on_allowlisted_paths_are_refused(method: str) -> None:
    decision = resolve_proxy_route("/tokenize", method, DEFAULT_PROXY_ROUTES)

    assert decision.route is None
    assert decision.status_code == 405
    assert decision.reason == REJECT_METHOD_NOT_ALLOWED


def test_backend_url_never_carries_dot_segments() -> None:
    backend = OpenAICompatibleBackend(
        base_url="http://vllm:8000/",
        http=httpx.AsyncClient(),
    )

    for path in DEFAULT_PROXY_ROUTES:
        route = resolve_proxy_route(path, "GET", DEFAULT_PROXY_ROUTES).route
        assert route is not None
        assert httpx.URL(backend.url_for(route)).path == path


def test_engine_key_replaces_caller_authorization() -> None:
    backend = OpenAICompatibleBackend(
        base_url="http://vllm:8000",
        http=httpx.AsyncClient(),
        api_key="engine-key",
    )

    headers = backend.forwarded_headers(
        {"authorization": "Bearer caller-token", "Authorization": "Basic x", "accept": "*/*"},
        request_id="r1",
        session_id=None,
    )

    assert headers["authorization"] == "Bearer engine-key"
    assert [key for key in headers if key.lower() == "authorization"] == ["authorization"]
    assert headers["accept"] == "*/*"
    assert headers["x-request-id"] == "r1"


def test_engine_key_is_added_when_caller_sends_none() -> None:
    backend = OpenAICompatibleBackend(
        base_url="http://vllm:8000",
        http=httpx.AsyncClient(),
        api_key="engine-key",
    )

    headers = backend.forwarded_headers({}, request_id="r1", session_id="s1")

    assert headers["authorization"] == "Bearer engine-key"
    assert headers["x-session-id"] == "s1"


def test_without_engine_key_caller_authorization_passes_through() -> None:
    backend = OpenAICompatibleBackend(
        base_url="http://vllm:8000",
        http=httpx.AsyncClient(),
        api_key="",
    )

    headers = backend.forwarded_headers(
        {"authorization": "Bearer caller-token"},
        request_id="r1",
        session_id=None,
    )

    assert backend.api_key is None
    assert headers["authorization"] == "Bearer caller-token"
