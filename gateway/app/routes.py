"""HTTP routes exposed by the OpenAI-compatible gateway application.

The proxy routes are thin on purpose: they read the request, shape it, and hand
one ``ProxyExchange`` the job of talking to the backend and recording what
happened. Telemetry and persistence are not written here - a route that has to
remember to log, measure and persist is a route that will eventually forget in
one branch and not the other.
"""

from __future__ import annotations

from typing import cast

import httpx
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.auth import REJECT_UNAUTHORIZED
from app.chat_payload import (
    apply_chat_payload_overrides,
    apply_generic_payload_overrides,
    model_label,
)
from app.exchange import ProxyExchange
from app.http_utils import (
    gateway_response_headers,
    parse_json_maybe,
    request_id_from_headers,
    session_id_from_headers,
)
from app.proxy_routes import (
    CATCH_ALL_METHODS,
    REJECT_METHOD_NOT_ALLOWED,
    REJECT_UNKNOWN_ROUTE,
    ProxyDecision,
    resolve_proxy_route,
)
from app.route_paths import (
    CHAT_COMPLETIONS_ROUTE,
    GATEWAY_METRICS_ROUTE,
    HEALTH_ROUTE,
    METRICS_ROUTE,
    PROXY_CATCH_ALL_ROUTE,
    ROOT_ROUTE,
)
from app.state import AppState

INVALID_PAYLOAD_BODY = b'{"error":"request body must be a JSON object"}'


def create_router() -> APIRouter:
    """Create the application router."""

    router = APIRouter()


    @router.get(HEALTH_ROUTE)
    async def health(request: Request) -> Response:
        """Return the backend health endpoint response."""

        return await _proxy_probe(_get_state(request.app), HEALTH_ROUTE)


    @router.get(METRICS_ROUTE)
    async def metrics(request: Request) -> Response:
        """Return the backend metrics endpoint response."""

        return await _proxy_probe(_get_state(request.app), METRICS_ROUTE)


    @router.get(GATEWAY_METRICS_ROUTE)
    async def gateway_metrics(request: Request) -> Response:
        """Expose Prometheus metrics collected by the gateway process."""

        state = _get_state(request.app)
        active_session_count = await state.session_tracker.active_session_count()

        if active_session_count is not None:
            state.metrics.set_active_sessions(active_session_count)

        # Sampled here rather than on every request: the breaker state is what
        # a scrape wants to know, and reading it costs nothing on this path.
        state.metrics.set_dependency_up(
            "valkey_runtime",
            state.session_tracker.available,
        )
        state.metrics.set_dependency_up(
            "valkey_store",
            state.session_store.available,
        )

        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


    @router.api_route(CHAT_COMPLETIONS_ROUTE, methods=["POST"])
    async def chat_completions(request: Request) -> Response:
        """Proxy one chat completion, tracking and persisting its dialog."""

        state = _get_state(request.app)
        settings = state.settings
        raw_body = await request.body()
        headers_in = dict(request.headers.items())
        request_id = request_id_from_headers(headers_in)
        session_id = session_id_from_headers(headers_in)
        payload = parse_json_maybe(raw_body.decode("utf-8", errors="replace"))

        session_first_request = await state.session_tracker.mark_seen(session_id)
        shaped = None

        if isinstance(payload, dict):
            shaped = apply_chat_payload_overrides(
                payload,
                forced_max_completion_tokens=settings.forced_max_completion_tokens,
                forced_thinking_disabled=settings.forced_thinking_disabled,
                enable_sampling_fallback_override=settings.enable_sampling_fallback_override,
                force_stream_usage=settings.force_stream_usage,
                tools_max_frequency_penalty=settings.tools_max_frequency_penalty,
                allowed_reasoning_efforts=settings.allowed_reasoning_efforts,
                disabled_reasoning_effort=settings.disabled_reasoning_effort,
            )
            payload = shaped.payload
            raw_body = shaped.raw_body
            state.metrics.request_overrides(shaped.overridden)

        exchange = ProxyExchange(
            state=state,
            route=CHAT_COMPLETIONS_ROUTE,
            method="POST",
            request_id=request_id,
            session_id=session_id,
            session_first_request=session_first_request,
            headers_in=headers_in,
            raw_body=raw_body,
            payload=payload if isinstance(payload, dict) else None,
            model=model_label(payload if isinstance(payload, dict) else None),
            stream=bool(payload.get("stream")) if isinstance(payload, dict) else False,
            fallback_params=shaped.fallback_params if shaped else None,
            usage_forced=shaped.usage_forced if shaped else False,
            overridden=shaped.overridden if shaped else None,
            record_transcript=True,
            track_inflight=True,
            client_ip=client_ip_of(request),
        )
        await exchange.open()

        # Branch: the body is not a JSON object, so the gateway cannot apply
        # OpenAI chat request handling and answers 400 itself without touching
        # the backend.
        if not isinstance(payload, dict):
            return await exchange.fail_locally(
                Response(
                    content=INVALID_PAYLOAD_BODY,
                    status_code=400,
                    headers=gateway_response_headers(
                        {},
                        request_id=request_id,
                        session_id=session_id,
                    ),
                    media_type="application/json",
                ),
                response_text=INVALID_PAYLOAD_BODY.decode("utf-8"),
            )

        return await exchange.run_chat(
            backend_headers=state.backend.forwarded_headers(
                headers_in,
                request_id=request_id,
                session_id=session_id,
            ),
            backend_url=state.backend.url_for(CHAT_COMPLETIONS_ROUTE),
        )


    @router.get(ROOT_ROUTE)
    async def root() -> PlainTextResponse:
        """Return a tiny human-readable status page for manual checks."""

        return PlainTextResponse("OpenAI-compatible gateway is up")

    return router


def create_proxy_router() -> APIRouter:
    """Create the catch-all router that proxies only allowlisted backend routes.

    It claims every path, so it must be included after all other routers:
    anything they did not match lands here and is either proxied as an
    allowlisted route or rejected without touching the backend.
    """

    router = APIRouter()


    @router.api_route(PROXY_CATCH_ALL_ROUTE, methods=list(CATCH_ALL_METHODS))
    async def allowlisted_proxy(full_path: str, request: Request) -> Response:
        """Proxy one allowlisted route with the same terminal records as chat."""

        state = _get_state(request.app)
        settings = state.settings
        method = request.method.upper()
        # The decoded path exactly as the server parsed it: no dot-segment
        # resolution, no slash merging, so ``/v1/../x`` is compared as written.
        decision = resolve_proxy_route(
            request.scope["path"],
            method,
            settings.proxy_routes,
        )

        # Branch: the path is not on the allowlist, or the method is not one an
        # allowlisted route takes. The gateway answers itself; the backend never
        # sees the request, and the caller's path stays out of every label.
        if decision.route is None:
            return await _reject(state, request, decision)

        route = decision.route
        raw_body = await request.body()
        headers_in = dict(request.headers.items())
        request_id = request_id_from_headers(headers_in)
        session_id = session_id_from_headers(headers_in)
        payload = parse_json_maybe(raw_body.decode("utf-8", errors="replace"))

        if isinstance(payload, dict) and settings.forced_thinking_disabled:
            payload, raw_body, _decoded_body = apply_generic_payload_overrides(
                payload,
                forced_thinking_disabled=settings.forced_thinking_disabled,
                allowed_reasoning_efforts=settings.allowed_reasoning_efforts,
                disabled_reasoning_effort=settings.disabled_reasoning_effort,
            )

        exchange = ProxyExchange(
            state=state,
            route=route,
            method=method,
            request_id=request_id,
            session_id=session_id,
            session_first_request=False,
            headers_in=headers_in,
            raw_body=raw_body,
            payload=payload,
            model=model_label(payload if isinstance(payload, dict) else None),
            client_ip=client_ip_of(request),
        )
        await exchange.open()

        return await exchange.run_passthrough(
            backend_headers=state.backend.forwarded_headers(
                headers_in,
                request_id=request_id,
                session_id=session_id,
            ),
            backend_url=state.backend.url_for(route),
            params=request.query_params,
        )

    return router


def client_ip_of(request: Request) -> str | None:
    """Return the peer address of the connection, as the gateway sees it.

    ``X-Forwarded-For`` is not consulted: nothing in front of the gateway sets
    it, so any value there was written by the caller.
    """

    return request.client.host if request.client else None


async def _reject(state: AppState, request: Request, decision: ProxyDecision) -> Response:
    """Answer a request the gateway does not proxy, and leave a trace of it."""

    method = request.method.upper()
    reason = decision.reason or REJECT_UNKNOWN_ROUTE
    state.metrics.rejected_request(method=method, reason=reason)
    await state.loki.log_rejected(
        method=method,
        path=request.scope["path"],
        query=request.url.query,
        status_code=decision.status_code,
        reason=reason,
        client_ip=client_ip_of(request),
        headers=request.headers,
    )

    if reason == REJECT_UNAUTHORIZED:
        # The body OpenAI answers a bad key with; the SDKs raise their
        # AuthenticationError on the 401 itself.
        return JSONResponse(
            {
                "error": {
                    "message": REJECT_MESSAGES[reason],
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "invalid_api_key",
                }
            },
            status_code=decision.status_code,
            headers={"WWW-Authenticate": "Bearer"},
        )

    return JSONResponse(
        {"error": {"message": REJECT_MESSAGES[reason], "code": decision.status_code}},
        status_code=decision.status_code,
    )


async def reject_unauthorized(request: Request) -> Response:
    """Answer a request without a valid gateway key; see ``app.auth``."""

    decision = ProxyDecision(route=None, status_code=401, reason=REJECT_UNAUTHORIZED)

    return await _reject(_get_state(request.app), request, decision)


REJECT_MESSAGES = {
    REJECT_UNKNOWN_ROUTE: "Not Found",
    REJECT_METHOD_NOT_ALLOWED: "Method Not Allowed",
    REJECT_UNAUTHORIZED: "Invalid API key. Send it as 'Authorization: Bearer <key>'.",
}


def _get_state(app: FastAPI) -> AppState:
    """Return the initialized gateway state from the FastAPI application."""

    return cast(AppState, app.state.gateway_state)


async def _proxy_probe(state: AppState, route: str) -> Response:
    """Relay one unauthenticated backend probe endpoint verbatim.

    Health and metrics probes are polled constantly by Prometheus and by the
    container healthcheck, so they stay outside the exchange lifecycle: logging
    and measuring them would drown the records that matter.
    """

    try:
        backend_response = await state.backend.request(
            method="GET",
            route=route,
            headers={},
            content=b"",
        )

    except httpx.HTTPError as exc:
        return JSONResponse(
            {
                "ok": False,
                "backend": "unavailable",
                "detail": type(exc).__name__,
            },
            status_code=503,
        )

    return Response(
        content=backend_response.content,
        status_code=backend_response.status_code,
        media_type=backend_response.headers.get("content-type"),
    )
