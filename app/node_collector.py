"""The app's traces and log lines to the OpenTelemetry collector of the shard it runs on, when the
shard names one (plan steps 179 and 1534, MC-D4: each cloud keeps its telemetry in its own store).

On AWS each machine of the cluster runs a collector for customers' apps, which takes traces and log
lines over OTLP gRPC on port 4317 and writes them to the app's own store. The chart names it in
OTEL_EXPORTER_OTLP_ENDPOINT, from its nodeCollectorEndpoint value (on AWS
http://customer-apps-collector.monitoring:4317). With no address, the default and Azure's case, the
app sends no OTLP at all: :mod:`app.telemetry` asks for nothing here, so no exporter starts and no
connection is tried.

The traces are the server span of each request and a client span for each outgoing call, over HTTP
and to the database. The log lines are the ones Application Insights gets: those of the ``app``
logger and every logger under it. Not figures: the collector takes none.
:mod:`app.node_collector_records` says what each record carries, and :mod:`app.telemetry` puts these
pieces together, beside the Azure Monitor path or on their own.
"""

from __future__ import annotations

import atexit
import importlib.util
import logging
import os
import threading
from typing import Any

import mssql_python
from opentelemetry.instrumentation.dbapi import DatabaseApiIntegration, wrap_connect
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.environment_variables import (
    OTEL_BLRP_MAX_EXPORT_BATCH_SIZE,
    OTEL_BSP_MAX_EXPORT_BATCH_SIZE,
)
from opentelemetry.sdk.resources import DEPLOYMENT_ENVIRONMENT, Resource
from opentelemetry.sdk.resources import SERVICE_NAME as SERVICE_NAME_ATTRIBUTE
from opentelemetry.sdk.trace import SpanProcessor

from app.database_check import DATABASE_CHECK_DRIVER_SETTING_NAMES
from app.logging_config import SERVICE_NAME, CorrelationIdFilter
from app.node_collector_records import (
    MAX_RECORDS_IN_ONE_CALL,
    NodeCollectorLineProcessor,
    NodeCollectorSpanProcessor,
)

# SQL Server, in OpenTelemetry's word for it, on each database client span (db.system).
SQL_SERVER_DATABASE_SYSTEM = "mssql"

# The prefix a SQL Server address may carry for its network protocol, as in EngineeringOps'
# Server=tcp:<server>,1433.
SQL_SERVER_TCP_PREFIX = "tcp:"


def is_node_collector_named(endpoint: str | None) -> bool:
    """True when the shard names its node collector: a value that is not empty or only spaces."""
    return bool(endpoint and endpoint.strip())


def build_node_collector_resource(environment: str | None) -> Resource:
    """What every span and log line the collector gets says about where it comes from: the app's
    own name, the one source the template uses for it, in service.name, and the environment it runs
    in (settings.environment) in deployment.environment."""
    return Resource.create(
        {SERVICE_NAME_ATTRIBUTE: SERVICE_NAME, DEPLOYMENT_ENVIRONMENT: environment}
    )


def build_node_collector_span_processor(endpoint: str) -> SpanProcessor:
    """Sends each span to the collector over gRPC once it has ended, from a thread of its own, so a
    collector that does not answer never holds a request: the spans wait in a queue, which drops
    the oldest once it holds 2048, and each send gives up after 10 seconds (the OpenTelemetry
    defaults). An http:// address, the collector's, is sent to without TLS.

    The exporter is imported here, so an app with no node collector never loads gRPC.
    """
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    return NodeCollectorSpanProcessor(
        OTLPSpanExporter(endpoint=endpoint.strip()),
        max_export_batch_size=_read_records_in_one_call(OTEL_BSP_MAX_EXPORT_BATCH_SIZE),
    )


def send_log_lines_to_node_collector(
    endpoint: str, logger_name: str, environment: str | None, span_processor: SpanProcessor
) -> None:
    """Sends each line of the named logger, and of every logger under it, to the collector as the
    spans are sent: over gRPC, from a thread of its own, from a queue that drops the oldest line
    once it holds 2048. span_processor is the one that sends the app's spans there: as the app
    stops, both send what they still hold at the same time.

    The lines have a provider of their own, so Application Insights, which has another, gets each
    line as it was. The library's own messages, such as a failed send, are written by its own
    loggers and not under the named one, so none of them comes back here to be sent.
    """
    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter

    line_provider = LoggerProvider(
        resource=build_node_collector_resource(environment), shutdown_on_exit=False
    )
    line_provider.add_log_record_processor(NodeCollectorLineProcessor())
    line_provider.add_log_record_processor(
        BatchLogRecordProcessor(
            OTLPLogExporter(endpoint=endpoint.strip()),
            max_export_batch_size=_read_records_in_one_call(OTEL_BLRP_MAX_EXPORT_BATCH_SIZE),
        )
    )
    handler = _NodeCollectorLineHandler(logger_provider=line_provider)
    handler.addFilter(CorrelationIdFilter())
    logging.getLogger(logger_name).addHandler(handler)
    _send_what_is_held_as_the_app_stops(line_provider, span_processor)


class _NodeCollectorLineHandler(LoggingHandler):
    """The OpenTelemetry handler, reporting a line it cannot write, such as one whose values do not
    fit its text, on the error output, as Python's own handlers do. So no line on its way to the
    collector ever fails the request that wrote it."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:
            self.handleError(record)


def _read_records_in_one_call(setting: str) -> int:
    """How many records go in one call: MAX_RECORDS_IN_ONE_CALL, or fewer when the pod asks for
    fewer in OpenTelemetry's own setting. Never more, as the collector refuses a call that is too
    large whole."""
    asked_for = os.environ.get(setting, "")
    if asked_for.isdecimal() and int(asked_for) > 0:
        return min(int(asked_for), MAX_RECORDS_IN_ONE_CALL)
    return MAX_RECORDS_IN_ONE_CALL


def _send_what_is_held_as_the_app_stops(
    line_provider: LoggerProvider, span_processor: SpanProcessor
) -> None:
    """Sends the lines and the spans still held at the same time as the process ends. Each has the
    library's 30 seconds, the time the spans alone had, so a collector that does not answer holds
    a stopping app no longer than before. One after the other, they could take twice that.

    The thread that sends the last spans is started now and waits, because Python's own guide to
    atexit rules out starting one while the process ends.
    """
    app_stops = threading.Event()

    def send_held_spans() -> None:
        app_stops.wait()
        span_processor.shutdown()

    held_spans_sender = threading.Thread(
        target=send_held_spans, name="NodeCollectorHeldSpansSender", daemon=True
    )
    held_spans_sender.start()

    def send_held_lines_and_spans() -> None:
        app_stops.set()
        line_provider.shutdown()
        held_spans_sender.join()

    atexit.register(send_held_lines_and_spans)


def instrument_outgoing_calls_of_urllib_and_httpx() -> None:
    """Records the outgoing calls made with urllib, the Python standard library's, and with httpx,
    as the Azure Monitor library does for an app with a connection string. With no connection
    string the library is not set up, so the app does it for the node collector.

    httpx only once the app installs it, as the library does: a new app's image holds none, and
    its instrumentation would write an error line at every start without it.
    """
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor

    URLLibInstrumentor().instrument()
    if importlib.util.find_spec("httpx") is not None:
        HTTPXClientInstrumentor().instrument()


def instrument_database_calls() -> None:
    """Makes a client span for each statement the app sends with Microsoft's SQL Server driver,
    the database check's ``SELECT 1`` included, naming the server, its port and the database. Its
    text is the statement only: the values handed with it are left out, and so are the user and
    the password.

    Once only: a second call would give each statement two spans.
    """
    if hasattr(mssql_python.connect, "__wrapped__"):
        return
    wrap_connect(
        __name__,
        mssql_python,
        "connect",
        SQL_SERVER_DATABASE_SYSTEM,
        # Nothing is read from the driver's connection object: it holds the server and the
        # database only inside its whole connection string, password included.
        connection_attributes={},
        db_api_integration_factory=_SqlServerDatabaseApiIntegration,
    )


def read_server_and_database(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """The server's name, its port and the database, from what the app hands the driver's connect:
    each setting by the driver's own name (the database check's form), or a connection string,
    in either spelling the database check reads. Nothing else is read, and nothing is kept that
    is not one of these three.

    The keys are the ones the OpenTelemetry database instrumentation reads: host, port, database.
    """
    settings = {name.lower(): value for name, value in kwargs.items() if isinstance(value, str)}
    connection_string = args[0] if args else kwargs.get("connection_str", "")
    if isinstance(connection_string, str):
        for part in connection_string.split(";"):
            name, _, value = part.partition("=")
            driver_name = DATABASE_CHECK_DRIVER_SETTING_NAMES.get(name.strip().lower())
            if driver_name in ("server", "database"):
                settings.setdefault(driver_name, value.strip())

    found: dict[str, Any] = {}
    server = settings.get("server", "").strip()
    if server.lower().startswith(SQL_SERVER_TCP_PREFIX):
        server = server[len(SQL_SERVER_TCP_PREFIX) :]
    host, _, port = server.partition(",")
    # A named instance (server\instance) is reached on the server's own name.
    host = host.split("\\", 1)[0].strip()
    if host:
        found["host"] = host
    if port.strip().isdigit():
        found["port"] = int(port.strip())
    database = settings.get("database", "").strip()
    if database:
        found["database"] = database
    return found


class _SqlServerDatabaseApiIntegration(DatabaseApiIntegration):
    """The OpenTelemetry database instrumentation's integration for one connection, made to read
    the server and the database from the connect call (read_server_and_database)."""

    def wrapped_connection(self, connect_method, args, kwargs):
        self.connection_props.update(read_server_and_database(args, kwargs))
        return super().wrapped_connection(connect_method, args, kwargs)
