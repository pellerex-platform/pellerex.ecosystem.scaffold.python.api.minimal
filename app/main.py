"""FastAPI application entry point (P1).

Run with::

    uvicorn app.main:app --host 0.0.0.0 --port <port-number>   # PY-D5

Health routes are served at the **root** (``/health/{startup,live,ready}``) with no ``/api``
prefix: the front door (ProxyApi) never counts or meters a call to exactly those three paths
(P2 / PY-D12).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_secrets, get_settings
from app.health_tester import HealthTester
from app.logging_config import configure_logging
from app.middleware import (
    CORRELATION_ID_HEADER,
    NO_STORE_HEADER,
    correlation_id_middleware,
    get_or_create_correlation_id,
    no_store_middleware,
)
from app.node_collector import is_node_collector_named
from app.request_operation import name_each_request
from app.telemetry import configure_telemetry, instrument_requests

# Instantiating the settings validates configuration at boot → fail fast (PY-D21).
settings = get_settings()

# Serilog-equivalent sinks: JSON console + daily-rolling files; App Insights export
# is attached to the "app" logger by configure_telemetry below (PY-D7 parity).
configure_logging(settings)
logger = logging.getLogger("app")

# Telemetry is configured before the FastAPI app is created, and the app records its requests
# once it is built, below (P5 / PY-D7): to Application Insights when the app has a connection
# string, and to the shard's node collector, with its log lines, when the shard names one (plan
# steps 179 and 1534).
telemetry_configured = configure_telemetry(
    settings.azure_app_insights_connection_string,
    logger_name="app",
    node_collector_endpoint=settings.node_collector_endpoint,
    environment=settings.environment,
)

# Routers are imported after telemetry is configured.
from app.routers import health, hello  # noqa: E402


@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- Startup ---
    logger.info("Starting up (environment=%s)", settings.environment)
    # Acquire shared resources here (DB pools, HTTP clients, ...). Touching get_secrets()
    # at startup surfaces a missing/misconfigured secret mount early rather than per-request.
    _ = get_secrets()
    # The health test: straight away and then once a minute it tests every check given here,
    # and the health routes answer from its last result. A new app has nothing to test. Add a
    # check when the app gains something it cannot work without, for example its database:
    #     HealthTester([HealthCheck(name="database", test=lambda: pool.execute("SELECT 1"))])
    app.state.health_tester = HealthTester([])
    health_test = asyncio.create_task(app.state.health_tester.run())
    yield
    # --- Shutdown (P10 / PY-D13) ---
    # uvicorn stops accepting connections and drains in-flight requests on SIGTERM, then runs
    # this block. Release the resources acquired above here.
    health_test.cancel()
    await asyncio.gather(health_test, return_exceptions=True)
    logger.info("Shutting down; releasing resources.")


# Swagger (/docs and /redoc) and the API description it reads (/openapi.json) answer only on
# the developer's own computer (ENVIRONMENT=development), like the .NET template and the
# platform's own services. To show them in another environment, change this line.
show_swagger = settings.environment == "development"

app = FastAPI(
    title="RepoUniqueNormalisedIdentifier",
    description="A minimal, parity-complete FastAPI Managed API scaffold.",
    version="1.0.0",
    debug=False,  # never leak stack traces in prod (P15 / PY-D21)
    lifespan=lifespan,
    docs_url="/docs" if show_swagger else None,
    redoc_url="/redoc" if show_swagger else None,
    openapi_url="/openapi.json" if show_swagger else None,
    # FastAPI 0.165 brought its own telemetry, which records the query string and validation
    # messages. Switched off: the request records come from instrument_requests below, which keeps
    # the query text out.
    telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False},
)

# A request record for each call, none for the health addresses (app/telemetry.py). Only when
# telemetry is configured: with neither a connection string nor a node collector the records would
# go nowhere. The app's middleware, added below, is inside the recorded request, so its log lines
# carry its operation.
if telemetry_configured:
    instrument_requests(app)
    # The request's name on every record the node collector gets (app/request_operation.py).
    if is_node_collector_named(settings.node_collector_endpoint):
        name_each_request(app)

# Middleware: the one added last runs first.

# The websites whose browser pages may call this app (cors_allowed_origins in config.{env}.json).
# With none listed, the default, no CORS handling is added and the app sends no origin headers. A
# listed website may use any method and header, never with the browser's cookies: callers send
# their token in the Authorization header. Added first, so the request line below also covers the
# browser checks (preflights) that Starlette's CORSMiddleware answers by itself.
if settings.cors_allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=False,
    )

# Correlation id + one structured request log line per request (PY-D7 parity).
app.middleware("http")(correlation_id_middleware)

# Cache-Control: no-store on every reply. Added last, so it also reaches the replies the
# middleware above write by themselves. The 500 reply is written outside every middleware, so its
# handler below sends the header too.
app.middleware("http")(no_store_middleware)

# Routes (all at root — no /api prefix; PY-D12).
app.include_router(health.router)
app.include_router(hello.router)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Pydantic request models validate input automatically; surface a clean 422 (PY-D21 / J3).
    return JSONResponse(
        status_code=422,
        content={"error": "validation_error", "detail": exc.errors()},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # Global handler — generic 500 envelope, NO stack trace in the response (P15 / PY-D21 / J4).
    # It runs outside every middleware, so it puts the request's id on its line and on the reply.
    correlation_id = get_or_create_correlation_id(request)
    logger.exception(
        "Unhandled error on %s %s",
        request.method,
        request.url.path,
        extra={"CorrelationId": correlation_id},
    )
    return JSONResponse(
        status_code=500,
        content={"error": "internal_server_error", "message": "An unexpected error occurred."},
        headers={**NO_STORE_HEADER, CORRELATION_ID_HEADER: correlation_id},
    )
