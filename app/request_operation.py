"""The name of the request the app is serving, such as ``GET /v1/orders/{id}``, kept for the records
the app sends to its shard's node collector (plan step 1534).

Pellerex's Logs page finds and groups the records of an app by this name. On AWS only the request's
own span would show it, so :mod:`app.node_collector_records` writes it, as ``RequestOperation``, on
that span, on every log line written while the request is served and on every outgoing call's span.

The name is the method and the route as the code declares it, never the address as it was called:
an address can hold an id or a person's details, and would make one name for each call. Set up only
when the shard names a node collector (:mod:`app.main`), so on Azure nothing here runs.
"""

from __future__ import annotations

from contextvars import ContextVar

from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from opentelemetry.util.http import sanitize_method
from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send

# The name's own name on every record. The portal's Logs page reads it by exactly this spelling,
# the same in every Pellerex API template.
REQUEST_OPERATION_ATTRIBUTE = "RequestOperation"

request_operation_var: ContextVar[str] = ContextVar("request_operation", default="")


def get_request_operation() -> str:
    """The name of the request being served ('' outside a request)."""
    return request_operation_var.get()


def build_request_operation(scope: Scope) -> str:
    """``GET /v1/orders/{id}`` for a call to that route, and the method alone for a call that
    matches none. A changing part of the route is its name in braces and nothing else: a route
    declared as ``/v1/files/{path:path}`` is named ``/v1/files/{path}``.

    A method outside HTTP's own is written ``_OTHER``, as Application Insights shows it: the caller
    chooses that word, so it could make one name for each call.
    """
    method = sanitize_method(scope["method"])
    route = _find_route(scope)
    return f"{method} {route}" if route else method


def _find_route(scope: Scope) -> str | None:
    """The route the app will answer the call with, found as the FastAPI instrumentation finds the
    one it names the request's span for: the first that takes the address and the method, or else
    one that takes the address with another method, which the app answers with 405."""
    route_of_another_method = None
    for route in iter_route_contexts(scope["app"].routes):
        match, _ = route.matches(scope)
        if match is Match.FULL:
            return route.path_format
        if match is Match.PARTIAL:
            route_of_another_method = route.path_format
    return route_of_another_method


class RequestOperationMiddleware:
    """Keeps each request's name while the request is served, health calls included."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        token = request_operation_var.set(build_request_operation(scope))
        try:
            await self._app(scope, receive, send)
        finally:
            request_operation_var.reset(token)


def name_each_request(app: FastAPI) -> None:
    """Puts RequestOperationMiddleware around everything the app runs for a request, the request's
    span and the handler of unhandled errors included. A middleware added with add_middleware runs
    inside both, so the span and the line that says a request failed would go without the name.

    Called after :func:`app.telemetry.instrument_requests`, which wraps the app the same way and
    looks for FastAPI's own middleware on the outside.
    """
    build_middleware_stack = app.build_middleware_stack
    app.build_middleware_stack = lambda: RequestOperationMiddleware(build_middleware_stack())
