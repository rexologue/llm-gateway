"""Shared HTTP route paths used by the gateway."""

from __future__ import annotations

ROOT_ROUTE = "/"
HEALTH_ROUTE = "/health"
METRICS_ROUTE = "/metrics"
GATEWAY_METRICS_ROUTE = "/gateway/metrics"
GATEWAY_SESSION_LIST_ROUTE = "/gateway/session_list"
GATEWAY_SESSION_DETAIL_ROUTE = "/gateway/session/{session_id}"

V1_ROUTE_PREFIX = "/v1"
CHAT_COMPLETIONS_ROUTE = f"{V1_ROUTE_PREFIX}/chat/completions"
# Matches every path no other route claimed. Registered last; it proxies only
# the allowlist from ``app.proxy_routes`` and rejects the rest.
PROXY_CATCH_ALL_ROUTE = "/{full_path:path}"

# Loki ``route`` label of a rejected request. The caller's path stays in the
# event body: as a label it would be unbounded.
REJECTED_ROUTE_LABEL = "rejected"

DEFAULT_OTEL_FASTAPI_EXCLUDED_URLS = (
    f"{GATEWAY_METRICS_ROUTE},{METRICS_ROUTE},{HEALTH_ROUTE},/$"
)
