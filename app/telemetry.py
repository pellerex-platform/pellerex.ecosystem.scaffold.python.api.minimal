"""Azure Monitor (Application Insights) telemetry wiring (P5 / PY-D7).

Uses the first-party ``azure-monitor-opentelemetry`` distro — the same App Insights
resource the .NET/Node services use. :func:`configure_telemetry` sets it up when the app starts,
and :func:`instrument_requests` makes the app, once it is built, record its requests (see
:mod:`app.main`). The connection string comes from the tokenised config value
``<azure-app-insights-connection-string-in-{env}>``.

opencensus is intentionally NOT used (the Django scaffold's deprecated path) — PY-D7.
"""

from __future__ import annotations

import logging
import re

from fastapi import FastAPI
from opentelemetry.trace import Span

from app.logging_config import CorrelationIdFilter
from app.middleware import HEALTH_PATHS

logger = logging.getLogger("app")

# The calls to the health addresses make no request record, as in the other templates: Kubernetes
# makes one every minute and the health test writes its own log line. The FastAPI instrumentation
# matches these against each call's address (scheme, host, port and path, without the query).
HEALTH_ADDRESSES = ",".join(rf"^[a-z]+://[^/]+{re.escape(path)}$" for path in sorted(HEALTH_PATHS))

# The address the monitor library asks for its own settings, at start and then about once an hour,
# with the requests library (azure.monitor.opentelemetry.exporter, _ONE_SETTINGS_CNAME). The call
# is the library's, not the app's, so it makes no outgoing call record.
MONITOR_LIBRARY_SETTINGS_ADDRESS = r"^https://settings\.sdk\.monitor\.azure\.com[:/]"

# The libraries the app instruments itself (instrument_requests, _instrument_outgoing_calls), so
# the monitor library leaves them alone: if it instrumented them first, the app's own instrumenting
# would be skipped, and with it what the app leaves out of the records (the health addresses, the
# query text and the library's own calls).
INSTRUMENTED_BY_THE_APP = ("fastapi", "requests", "urllib3")

# Every trace is kept: telemetry keeps every row (the owner's rule of 6 Nov 2026, for the templates
# too since 18 Dec 2026). Given no sampling setting, the monitor library keeps at most 5 traces a
# second (its RateLimitedSampler, traces_per_second 5.0) and drops the rest. Given sampling_ratio,
# it takes its ApplicationInsightsSampler instead, which at 1.0 keeps every trace, each at sample
# rate 100 (azure.monitor.opentelemetry 1.8.12, _configure._setup_tracing).
SAMPLING_RATIO_KEEPING_EVERY_TRACE = 1.0


def _looks_configured(connection_string: str | None) -> bool:
    """True only for a real, substituted connection string.

    Guards against running locally (no value) or against an unsubstituted token /
    ``*-placeholder>`` left by the tokeniser, so the app still boots without telemetry.
    """
    if not connection_string:
        return False
    cs = connection_string.strip()
    if not cs or cs.startswith("<") or cs.endswith("-placeholder>"):
        return False
    return "InstrumentationKey=" in cs or "IngestionEndpoint=" in cs


def configure_telemetry(connection_string: str | None, logger_name: str = "app") -> bool:
    """Configure Azure Monitor if a real connection string is present. Returns whether it did.

    Never raises — telemetry wiring must not stop the app from serving traffic.
    """
    if not _looks_configured(connection_string):
        logger.info("Azure Monitor telemetry not configured (no connection string); skipping.")
        return False
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor

        configure_azure_monitor(
            connection_string=connection_string,
            logger_name=logger_name,
            sampling_ratio=SAMPLING_RATIO_KEEPING_EVERY_TRACE,
            instrumentation_options={name: {"enabled": False} for name in INSTRUMENTED_BY_THE_APP},
        )
        _instrument_outgoing_calls()
        # The exporter's handler sits on this logger and runs before the root sinks, so it
        # needs the correlation filter itself: without it only the request line, which sets
        # the id on its own record, would reach App Insights with the request's id.
        for handler in logging.getLogger(logger_name).handlers:
            handler.addFilter(CorrelationIdFilter())
        logger.info("Azure Monitor telemetry configured.")
        return True
    except Exception:  # pragma: no cover - defensive; never crash on telemetry wiring
        logger.exception("Failed to configure Azure Monitor telemetry.")
        return False


def instrument_requests(app: FastAPI) -> None:
    """Makes the app send a request record for each call, as the other templates do: none for the
    health addresses, and none with the query text. Every one is kept, however busy the app is
    (SAMPLING_RATIO_KEEPING_EVERY_TRACE).

    The monitor library would record the requests of an app built from its own FastAPI class, but
    :mod:`app.main` builds the app from the class it imported before the library was set up, so
    the app is instrumented here, after it is built. Only the request itself is recorded: the
    steps of reading the call and writing the answer (the receive and send spans) would each be an
    outgoing call record, which no other template sends. FastAPI's own telemetry stays off.
    """
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=HEALTH_ADDRESSES,
        exclude_spans=["receive", "send"],
        server_request_hook=_remove_query_text,
    )


def _remove_query_text(span: Span, scope: dict) -> None:
    """Removes the query text (the part of the address after the question mark) from the address
    of the request record: it can carry values the caller or the platform's gateway adds to a
    call, and no log holds a query string (the scaffold safe defaults, decided 29 Nov 2026).

    The FastAPI instrumentation runs this as each request starts. The record's address comes from
    the call's full address, http.url (or url.full with the newer attribute names), which holds
    the query; the path the record is named for holds none.
    """
    # A call the sampling leaves out has a span that records nothing and holds no attributes.
    if not span.is_recording():
        return
    for attribute in ("http.url", "url.full"):
        address = span.attributes.get(attribute)
        if isinstance(address, str) and "?" in address:
            span.set_attribute(attribute, address.split("?", 1)[0])


def _instrument_outgoing_calls() -> None:
    """Records the app's own outgoing calls made with requests or urllib3, as the monitor library
    would, but leaves out the calls the library makes to its settings address. requests sends
    through urllib3, which records a call itself when requests leaves it out, so both are told.
    """
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor

    RequestsInstrumentor().instrument(excluded_urls=MONITOR_LIBRARY_SETTINGS_ADDRESS)
    URLLib3Instrumentor().instrument(excluded_urls=MONITOR_LIBRARY_SETTINGS_ADDRESS)
