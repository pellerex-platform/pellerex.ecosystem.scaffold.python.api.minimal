"""Health routes (P2 / PY-D12).

``/health/{startup,live,ready}`` at the **root** (no ``/api`` prefix). The platform depends on
these exact paths: the Dockerfile HEALTHCHECK hits ``/health/startup``, the front door (ProxyApi)
never counts or meters a call to exactly these three paths, and the chart's Kubernetes checks call
them.

Each answers one word from the last result of the health test (:mod:`app.health_tester`):
``Healthy`` (200) or ``Unhealthy`` (503). Anyone can call them, so what failed and why goes to the
health test's log line only. The words are ASP.NET Core's own, which the .NET scaffold answers
with, so an app answers the same in every language.

``/health/database`` sits beside them and is not one of them: each time it is called it checks
whether this copy of the app reaches its database (:mod:`app.database_check`). The health test does
not run it and no Kubernetes check calls it, so a database that is down never takes the app's
copies out of service or restarts them.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import Secrets, get_secrets
from app.database_check import DatabaseCheckAnswer, check_database

router = APIRouter(tags=["health"])


def _answer(healthy: bool) -> PlainTextResponse:
    if healthy:
        return PlainTextResponse("Healthy")
    return PlainTextResponse("Unhealthy", status_code=503)


@router.get("/health/startup", response_class=PlainTextResponse)
async def startup(request: Request) -> PlainTextResponse:
    """Healthy once the first health test has finished, whatever it found."""
    return _answer(request.app.state.health_tester.started())


@router.get("/health/live", response_class=PlainTextResponse)
async def live(request: Request) -> PlainTextResponse:
    """Healthy when the last health test passed."""
    return _answer(request.app.state.health_tester.healthy())


@router.get("/health/ready", response_class=PlainTextResponse)
async def ready(request: Request) -> PlainTextResponse:
    """Healthy when the last health test passed."""
    return _answer(request.app.state.health_tester.healthy())


@router.get("/health/database")
async def database(secrets: Annotated[Secrets, Depends(get_secrets)]) -> JSONResponse:
    """``{"database": "reached"}`` (200), ``{"database": "not-reached"}`` (503), or
    ``{"database": "none"}`` (200) when the app has no connection string.

    The route checks no caller and answers nothing more than that one word. Who may ask is the
    front door's decision: only Pellerex's own move job (the owner's decision of 22 Dec 2026).
    """
    answer = await check_database(secrets.db_connection_string)
    status_code = 503 if answer is DatabaseCheckAnswer.NOT_REACHED else 200
    return JSONResponse({"database": answer}, status_code=status_code)
