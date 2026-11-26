"""Allowlist of backend routes the gateway proxies besides chat completions.

The gateway used to forward every ``/v1/*`` path to the engine by gluing the
caller's path onto the backend base URL. httpx resolves dot segments before it
sends, so ``/v1/../scale_elastic_ep`` reached the engine as
``/scale_elastic_ep``: the whole engine API, admin routes included, sat behind
the gateway port. Since then only exact paths from an allowlist are proxied, and
the backend URL is built from the allowlisted entry, never from what the caller
sent.

Everything here is pure, so the decision is testable without an application.
"""

from __future__ import annotations

from dataclasses import dataclass

# Routes proxied when ``GATEWAY_PROXY_ROUTES`` is not set. ``/v1/models`` is
# polled by clients before calls; ``/tokenize`` and ``/detokenize`` let callers
# count tokens through the gateway instead of reaching the engine port.
DEFAULT_PROXY_ROUTES = ("/v1/models", "/tokenize", "/detokenize")

# Methods the allowlisted routes accept. The engine routes above are read with
# GET or POST only; anything else is answered by the gateway itself.
PROXY_METHODS = frozenset({"GET", "POST"})

# Methods the catch-all route is registered for, so that a rejection is counted
# and logged by the gateway instead of answered silently by the framework. The
# list also bounds the ``method`` metric label.
CATCH_ALL_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")

REJECT_UNKNOWN_ROUTE = "unknown_route"
REJECT_METHOD_NOT_ALLOWED = "method_not_allowed"

# Characters and sequences that never appear in a route the gateway proxies.
# They are checked on the configured allowlist, where a typo would otherwise
# reopen the hole this module closes.
_FORBIDDEN_IN_ROUTE = ("..", "//", "\\", "@", "?", "#", "%", "{", "}", ":", " ")


@dataclass(frozen=True, slots=True)
class ProxyDecision:
    """What the gateway does with one non-chat request.

    ``route`` is the allowlisted path to proxy, taken from the allowlist itself.
    When it is ``None`` the request is rejected with ``status_code`` and
    ``reason``.
    """

    route: str | None
    status_code: int = 200
    reason: str | None = None


def parse_proxy_routes(raw: str | None) -> tuple[str, ...]:
    """Return the validated allowlist from a comma-separated setting.

    ``None`` means the setting is absent and the defaults apply; an empty string
    means the operator wants no generic routes at all.
    """

    if raw is None:
        return DEFAULT_PROXY_ROUTES

    routes: list[str] = []

    for item in raw.split(","):
        route = item.strip()

        if not route:
            continue

        if not route.startswith("/") or route == "/":
            raise ValueError(f"proxy route must be an absolute path: {route!r}")

        bad = [token for token in _FORBIDDEN_IN_ROUTE if token in route]
        if bad:
            raise ValueError(f"proxy route {route!r} contains forbidden {bad[0]!r}")

        if route not in routes:
            routes.append(route)

    return tuple(routes)


def resolve_proxy_route(
    path: str,
    method: str,
    allowed: tuple[str, ...],
) -> ProxyDecision:
    """Decide whether one request path is proxied, and to which route.

    The match is exact on the decoded request path: no prefix match, no
    normalization. ``/v1/../tokenize``, ``/v1/models/`` and ``//tokenize`` are
    all different strings from ``/tokenize`` and are rejected.
    """

    for route in allowed:
        if path == route:
            if method.upper() not in PROXY_METHODS:
                return ProxyDecision(
                    route=None,
                    status_code=405,
                    reason=REJECT_METHOD_NOT_ALLOWED,
                )

            return ProxyDecision(route=route)

    return ProxyDecision(route=None, status_code=404, reason=REJECT_UNKNOWN_ROUTE)
