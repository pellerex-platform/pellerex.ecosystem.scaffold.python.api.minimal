"""Azure Monitor (Application Insights) telemetry wiring (P5 / PY-D7).

Uses the first-party ``azure-monitor-opentelemetry`` distro — the same App Insights
resource the .NET/Node services use. :func:`configure_telemetry` sets it up when the app starts,
and :func:`instrument_requests` makes the app, once it is built, record its requests (see
:mod:`app.main`). The connection string comes from the tokenised config value
``<azure-app-insights-connection-string-in-{env}>``.

opencensus is intentionally NOT used (the Django scaffold's deprecated path) — PY-D7.

On a shard that names its node collector (OTEL_EXPORTER_OTLP_ENDPOINT), the same traces and log
lines also go to that collector over OTLP gRPC, or only there when the app has no connection string
(:mod:`app.node_collector`).
"""

from __future__ import annotations

import logging
import os
import re

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.context import Context
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk import trace as trace_sdk
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Span, SpanKind

from app.logging_config import SERVICE_NAME, CorrelationIdFilter, TelemetryLineHandler
from app.middleware import HEALTH_PATHS
from app.node_collector import (
    build_node_collector_resource,
    build_node_collector_span_processor,
    instrument_database_calls,
    instrument_outgoing_calls_of_urllib_and_httpx,
    is_node_collector_named,
    send_log_lines_to_node_collector,
)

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


def configure_telemetry(
    connection_string: str | None,
    logger_name: str = "app",
    node_collector_endpoint: str | None = None,
    environment: str | None = None,
) -> bool:
    """Configure Azure Monitor if a real connection string is present, and send the traces and the
    log lines to the shard's node collector too if the shard names one (:mod:`app.node_collector`),
    naming the environment the app runs in on them. Returns whether the app records its traces at
    all, to either or both.

    With no node collector address, nothing of the node collector is set up, and Azure Monitor is
    given only its own options.

    Never raises — telemetry wiring must not stop the app from serving traffic.
    """
    sends_to_node_collector = is_node_collector_named(node_collector_endpoint)
    if not _looks_configured(connection_string):
        logger.info("Azure Monitor telemetry not configured (no connection string); skipping.")
        if sends_to_node_collector:
            return _configure_node_collector_only(node_collector_endpoint, logger_name, environment)
        return False
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor

        # Every record the app sends names the app (its cloud role in App Insights), as the Go and
        # Java templates name theirs: the library takes the role from the service name, and without
        # one every record says unknown_service:python. The name is given in OTEL_SERVICE_NAME,
        # before the library is set up, because the library reads it from that setting for every
        # record, its own counts of what it has sent (Item_Success_Count and the others) included.
        # A resource given in code would not reach those counts: they come from a meter the library
        # makes itself. SERVICE_NAME is the one source, so it replaces any value set before.
        os.environ["OTEL_SERVICE_NAME"] = SERVICE_NAME
        span_processors: list[trace_sdk.SpanProcessor] = [
            _OutgoingCallQueryTextRemovingSpanProcessor()
        ]
        node_collector_options = {}
        if sends_to_node_collector:
            # The same tracer sends each span to the node collector as well, so the collector gets
            # every trace the monitor library keeps, which is every one. The tracer's resource
            # names the environment too, as the collector's spans must. App Insights' records keep
            # the app's name as their cloud role; the environment reaches App Insights only in the
            # resource record the monitor library sends beside the traces (_OTELRESOURCE_).
            node_collector_span_processor = build_node_collector_span_processor(
                node_collector_endpoint
            )
            span_processors.append(node_collector_span_processor)
            node_collector_options["resource"] = build_node_collector_resource(environment)
        configure_azure_monitor(
            connection_string=connection_string,
            logger_name=logger_name,
            sampling_ratio=SAMPLING_RATIO_KEEPING_EVERY_TRACE,
            span_processors=span_processors,
            instrumentation_options={name: {"enabled": False} for name in INSTRUMENTED_BY_THE_APP},
            **node_collector_options,
        )
        _instrument_outgoing_calls()
        if sends_to_node_collector:
            instrument_database_calls()
        _send_lines_with_the_apps_own_handler(logging.getLogger(logger_name))
        # The exporter's handler sits on this logger and runs before the root sinks, so it
        # needs the correlation filter itself: without it only the lines that set the id on
        # their own record would reach App Insights with the request's id.
        for handler in logging.getLogger(logger_name).handlers:
            handler.addFilter(CorrelationIdFilter())
        # After the monitor library, which adds no handler to a logger that has one of this kind.
        if sends_to_node_collector:
            send_log_lines_to_node_collector(
                node_collector_endpoint, logger_name, environment, node_collector_span_processor
            )
        logger.info("Azure Monitor telemetry configured.")
        return True
    except Exception:  # pragma: no cover - defensive; never crash on telemetry wiring
        logger.exception("Failed to configure Azure Monitor telemetry.")
        return False


def _send_lines_with_the_apps_own_handler(app_logger: logging.Logger) -> None:
    """Puts TelemetryLineHandler in the place of the handler the monitor library added to the app's
    logger. It sends the same lines to the same place, through the library's own provider, in the
    format the library was given (PYTHON_APPLICATIONINSIGHTS_LOGGING_FORMAT), if any."""
    for library_handler in app_logger.handlers[:]:
        if type(library_handler) is LoggingHandler:
            line_handler = TelemetryLineHandler(logger_provider=get_logger_provider())
            line_handler.setFormatter(library_handler.formatter)
            app_logger.removeHandler(library_handler)
            app_logger.addHandler(line_handler)


def _configure_node_collector_only(
    endpoint: str, logger_name: str, environment: str | None
) -> bool:
    """Sends the traces and the log lines to the node collector alone, on a shard that names one and
    gives the app no Application Insights connection string. The spans are the ones the Azure
    Monitor path records: each request (instrument_requests), and each outgoing call without its
    query text, made with requests, urllib3, urllib or httpx, plus each statement sent to the
    database. The lines are the ones that path sends, those of the named logger.

    Every trace is kept, as in the Azure Monitor path: the tracer keeps each span whatever the
    caller's trace header or OTEL_TRACES_SAMPLER says.
    """
    try:
        tracer_provider = trace_sdk.TracerProvider(
            sampler=ALWAYS_ON, resource=build_node_collector_resource(environment)
        )
        tracer_provider.add_span_processor(_OutgoingCallQueryTextRemovingSpanProcessor())
        span_processor = build_node_collector_span_processor(endpoint)
        tracer_provider.add_span_processor(span_processor)
        trace.set_tracer_provider(tracer_provider)
        _instrument_outgoing_calls()
        instrument_outgoing_calls_of_urllib_and_httpx()
        instrument_database_calls()
        send_log_lines_to_node_collector(endpoint, logger_name, environment, span_processor)
        logger.info("Traces and log lines sent to the node collector only (no connection string).")
        return True
    except Exception:  # pragma: no cover - defensive; never crash on telemetry wiring
        logger.exception("Failed to configure the traces and log lines to the node collector.")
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


def _remove_query_text(span: Span, scope: dict | None = None) -> None:
    """Removes the query text (the part of the address after the question mark) from the address
    of a request record or an outgoing call record: it can carry values the caller or the
    platform's gateway adds to a call, and no log holds a query string (the scaffold safe
    defaults, decided 29 Nov 2026).

    The FastAPI instrumentation runs this as each request starts, with the call's scope, and
    _OutgoingCallQueryTextRemovingSpanProcessor as each outgoing call starts. The record's address
    comes from the call's full address, http.url (or url.full with the newer attribute names),
    which holds the query; the path the record is named for holds none.
    """
    # A call the sampling leaves out has a span that records nothing and holds no attributes.
    if not span.is_recording():
        return
    for attribute in ("http.url", "url.full"):
        address = span.attributes.get(attribute)
        if isinstance(address, str) and "?" in address:
            span.set_attribute(attribute, address.split("?", 1)[0])


class _OutgoingCallQueryTextRemovingSpanProcessor(trace_sdk.SpanProcessor):
    """Records each outgoing call of the app without the query text of its address, as the .NET
    and Java templates do: the record keeps the address up to the question mark, its name (the
    method and the path), the answer and the time the call took. The call itself still goes out
    with its query.

    The monitor library runs it as each record (span) starts, whichever library makes the call:
    requests and urllib3, which the app instruments itself, and urllib, the Python standard
    library's, which the monitor library instruments. With no connection string, on a shard that
    names its node collector, the app's own tracer runs it the same way. Each of them gives the
    record its address as it starts it, and the record is sent once the call has ended. A request
    record loses its query text in instrument_requests, so only outgoing calls are handled here.
    """

    def on_start(self, span: trace_sdk.Span, parent_context: Context | None = None) -> None:
        if span.kind is SpanKind.CLIENT:
            _remove_query_text(span)


def _instrument_outgoing_calls() -> None:
    """Records the app's own outgoing calls made with requests or urllib3, as the monitor library
    would, but leaves out the calls the library makes to its settings address. requests sends
    through urllib3, which records a call itself when requests leaves it out, so both are told.
    """
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor

    RequestsInstrumentor().instrument(excluded_urls=MONITOR_LIBRARY_SETTINGS_ADDRESS)
    URLLib3Instrumentor().instrument(excluded_urls=MONITOR_LIBRARY_SETTINGS_ADDRESS)
