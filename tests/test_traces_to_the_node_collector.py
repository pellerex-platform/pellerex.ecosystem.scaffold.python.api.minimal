"""A new app sends its traces to its shard's node collector when the shard names one, as AWS
shards do (plan step 179): the server span of each request and a client span for each outgoing
call, over HTTP and to the database, each naming the app and its environment, over OTLP gRPC. It
does so beside Azure Monitor when the app has a connection string, and alone when it has none.
With no address, the default and Azure's case, it starts no exporter, tries no connection, and
Azure Monitor is set up exactly as before. A collector that does not answer never slows the app's
requests."""

import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import mssql_python
import pytest
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import SpanKind

from app import node_collector, telemetry
from app.config import Settings
from app.logging_config import SERVICE_NAME

ROOT = Path(__file__).parent.parent

CONNECTION_STRING = "InstrumentationKey=00000000-0000-0000-0000-000000000000"

# The node collector's address on AWS shards.
AWS_NODE_COLLECTOR = "http://customer-apps-collector.monitoring:4317"

# The database connection string, in the form EngineeringOps writes into the app's vault.
DATABASE_CONNECTION_STRING = (
    "Server=tcp:sql.example.com,1433;Initial Catalog=orders;Persist Security Info=False;"
    "User ID=orders-app;Password=secret-p4ssword;MultipleActiveResultSets=True;Encrypt=True;"
    "TrustServerCertificate=False;Connection Timeout=30;"
)

# OTLP's numbers for the kinds of span.
OTLP_SERVER_SPAN = 2
OTLP_CLIENT_SPAN = 3

# The attribute the monitor library's sampler puts on each span it keeps.
MONITOR_LIBRARY_SAMPLE_RATE = "_MS.sampleRate"

# Run in a process of its own: the tracing of a whole process is set up once, and the monitor
# library starts threads of its own, which the other tests must not run with. A stand-in node
# collector, a real gRPC server on this computer, keeps every span it is sent over OTLP. The app
# answers one call that calls a stand-in service with requests, with a query, then its database
# check, with the SQL Server driver standing in for a database that answers, then a health
# address. The spans are sent, then printed as JSON, and the process ends without waiting.
SEND_TO_A_STAND_IN_NODE_COLLECTOR = """
import json, os, sys, threading
from concurrent import futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grpc
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

received = []


class StandInNodeCollector(trace_service_pb2_grpc.TraceServiceServicer):
    def Export(self, request, context):
        received.append(request)
        return trace_service_pb2.ExportTraceServiceResponse()


collector = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
trace_service_pb2_grpc.add_TraceServiceServicer_to_server(StandInNodeCollector(), collector)
collector_port = collector.add_insecure_port("127.0.0.1:0")
collector.start()
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://127.0.0.1:{collector_port}"


class StandInService(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


service = ThreadingHTTPServer(("127.0.0.1", 0), StandInService)
threading.Thread(target=service.serve_forever, daemon=True).start()
service_address = f"http://127.0.0.1:{service.server_address[1]}"

# The driver's connect answers as a database that answers would. It is replaced before the app is
# set up, as the instrumentation wraps the connect the driver has then.
import mssql_python


class StandInCursor:
    def execute(self, statement, *args):
        return self

    def fetchone(self):
        return (1,)


class StandInConnection:
    timeout = 0

    def cursor(self):
        return StandInCursor()

    def close(self):
        pass


mssql_python.connect = lambda *args, **kwargs: StandInConnection()

import requests
from fastapi.testclient import TestClient
from opentelemetry import trace
from app.config import Secrets, get_secrets
from app.main import app


@app.get("/v1/calls-out")
def calls_out():
    requests.get(f"{service_address}/orders/42?token=secret-in-query", timeout=10)
    return {}


app.dependency_overrides[get_secrets] = lambda: Secrets(DbConnectionString=sys.argv[1])

with TestClient(app) as client:
    assert client.get("/v1/calls-out").status_code == 200
    assert client.get("/health/database").json() == {"database": "reached"}
    client.get("/health/ready")

assert trace.get_tracer_provider().force_flush()


def value(attribute):
    return getattr(attribute.value, attribute.value.WhichOneof("value"))


spans = []
for request in received:
    for resource_spans in request.resource_spans:
        resource = {a.key: value(a) for a in resource_spans.resource.attributes}
        for scope_spans in resource_spans.scope_spans:
            for span in scope_spans.spans:
                spans.append({
                    "name": span.name,
                    "kind": span.kind,
                    "trace_id": span.trace_id.hex(),
                    "span_id": span.span_id.hex(),
                    "parent_span_id": span.parent_span_id.hex(),
                    "attributes": {a.key: value(a) for a in span.attributes},
                    "resource": resource,
                })
print(json.dumps(spans), flush=True)
os._exit(0)
"""

REQUESTS_WHILE_THE_COLLECTOR_HANGS = 200

# The longest a call may take while the collector does not answer. A call that waited for a send
# would take as long as the send does, 10 seconds, the OpenTelemetry default. Half of that tells the
# two apart, and leaves room for a computer that is busy with other work.
MOST_SECONDS_FOR_ONE_REQUEST = 5

# Run in a process of its own, as above. The node collector's address is a port on this computer
# that takes each connection and never answers on it, so every send waits until it gives up after
# 10 seconds. The queue of spans waiting to be sent is made small, so it fills at once. The app
# answers its calls one after another, each timed. The process ends without waiting.
ANSWER_WHILE_THE_COLLECTOR_HANGS = f"""
import json, os, socket, threading, time

never_answers = socket.socket()
never_answers.bind(("127.0.0.1", 0))
never_answers.listen(16)
connections = []


def take_each_connection_and_never_answer():
    while True:
        connection, _ = never_answers.accept()
        connections.append(connection)


threading.Thread(target=take_each_connection_and_never_answer, daemon=True).start()
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://127.0.0.1:{{never_answers.getsockname()[1]}}"
os.environ["OTEL_BSP_MAX_QUEUE_SIZE"] = "8"
os.environ["OTEL_BSP_MAX_EXPORT_BATCH_SIZE"] = "4"
os.environ["OTEL_BSP_SCHEDULE_DELAY"] = "10"

from fastapi.testclient import TestClient
from app.main import app

slowest = 0.0
with TestClient(app) as client:
    for _ in range({REQUESTS_WHILE_THE_COLLECTOR_HANGS}):
        start = time.perf_counter()
        assert client.get("/v1/hello").status_code == 200
        slowest = max(slowest, time.perf_counter() - start)

deadline = time.monotonic() + 5
while not connections and time.monotonic() < deadline:
    time.sleep(0.05)
print(json.dumps({{"slowest": slowest, "connections": len(connections)}}), flush=True)
os._exit(0)
"""


def run_in_a_process_of_its_own(script: str, tmp_path: Path, *args: str, **environment: str):
    """Runs the script with the app's folder on the path and in production, as a pod runs it,
    with nothing from the test's own surroundings that names an app or a collector. It has no
    Application Insights, whatever the app's own config holds: a test that wants it names it."""
    left_out = {
        "OTEL_SERVICE_NAME",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_RESOURCE_ATTRIBUTES",
    }
    run = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=ROOT,
        env={
            **{name: value for name, value in os.environ.items() if name not in left_out},
            "PYTHONPATH": str(ROOT),
            "ENVIRONMENT": "production",
            "LOG_FILE_ENABLED": "false",
            "AZURE_APP_INSIGHTS_CONNECTION_STRING": "",
            # The monitor library keeps the records it could not send in the temporary folder.
            "TMPDIR": str(tmp_path),
            # No call to the monitor library's settings address at Microsoft, and none of its usage
            # reports to Microsoft, from a test.
            "APPLICATIONINSIGHTS_CONTROLPLANE_DISABLED": "true",
            "APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL": "true",
            **environment,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.splitlines()[-1])


# The two ways a shard that names its node collector runs the app: beside Azure Monitor, when the
# app's config holds a connection string, here one whose addresses are a closed port on this
# computer; and alone, when it holds none.
ALONGSIDE_AZURE_MONITOR = {
    "AZURE_APP_INSIGHTS_CONNECTION_STRING": (
        "InstrumentationKey=00000000-0000-0000-0000-000000000000;"
        "IngestionEndpoint=http://127.0.0.1:9/;LiveEndpoint=http://127.0.0.1:9/"
    )
}


@pytest.fixture(
    scope="module",
    params=[{}, ALONGSIDE_AZURE_MONITOR],
    ids=["node collector alone", "node collector beside Azure Monitor"],
)
def spans_the_collector_got(request, tmp_path_factory) -> list[dict]:
    return run_in_a_process_of_its_own(
        SEND_TO_A_STAND_IN_NODE_COLLECTOR,
        tmp_path_factory.mktemp("monitor-library"),
        DATABASE_CONNECTION_STRING,
        **request.param,
    )


def spans_of_the_call(spans: list[dict], server_span_name: str) -> tuple[dict, list[dict]]:
    """The server span of the one call named so, and the other spans of its trace."""
    (server,) = [span for span in spans if span["name"] == server_span_name]
    others = [
        span
        for span in spans
        if span["trace_id"] == server["trace_id"] and span["span_id"] != server["span_id"]
    ]
    return server, others


def test_one_request_sends_its_server_span_and_its_outgoing_call_span_to_the_node_collector(
    spans_the_collector_got,
):
    server, others = spans_of_the_call(spans_the_collector_got, "GET /v1/calls-out")

    assert server["kind"] == OTLP_SERVER_SPAN
    assert [(span["name"], span["kind"], span["parent_span_id"]) for span in others] == [
        ("GET", OTLP_CLIENT_SPAN, server["span_id"])
    ]


def test_every_span_the_node_collector_gets_names_the_app_and_its_environment(
    spans_the_collector_got,
):
    assert spans_the_collector_got
    assert {
        (span["resource"]["service.name"], span["resource"]["deployment.environment"])
        for span in spans_the_collector_got
    } == {(SERVICE_NAME, "production")}


def test_the_database_check_sends_a_client_span_naming_the_server_and_the_database(
    spans_the_collector_got,
):
    server, others = spans_of_the_call(spans_the_collector_got, "GET /health/database")

    (database_call,) = others
    assert database_call["name"] == "SELECT"
    assert database_call["kind"] == OTLP_CLIENT_SPAN
    assert database_call["parent_span_id"] == server["span_id"]
    # Beside Azure Monitor, the monitor library's sampler marks each span it keeps with its sample
    # rate, 100 (in percent): that mark is the library's, not the database call's.
    attributes = {
        name: value
        for name, value in database_call["attributes"].items()
        if name != MONITOR_LIBRARY_SAMPLE_RATE
    }
    assert attributes == {
        "db.system": "mssql",
        "db.name": "orders",
        "db.statement": "SELECT 1",
        "net.peer.name": "sql.example.com",
        "net.peer.port": 1433,
        "RequestOperation": "GET /health/database",
    }


def test_no_span_the_node_collector_gets_holds_the_query_text_or_the_database_sign_in(
    spans_the_collector_got,
):
    _, (outgoing_call,) = spans_of_the_call(spans_the_collector_got, "GET /v1/calls-out")
    sent = json.dumps(spans_the_collector_got)

    assert outgoing_call["attributes"]["http.url"].endswith("/orders/42")
    for secret in ("secret-in-query", "secret-p4ssword", "orders-app"):
        assert secret not in sent


def test_the_health_addresses_send_no_span_to_the_node_collector(spans_the_collector_got):
    assert not [span for span in spans_the_collector_got if "/health/ready" in span["name"]]


def test_a_collector_that_does_not_answer_never_slows_the_apps_requests(tmp_path):
    answered = run_in_a_process_of_its_own(ANSWER_WHILE_THE_COLLECTOR_HANGS, tmp_path)

    # The app tried to send while it answered: the collector's port took a connection.
    assert answered["connections"] >= 1
    assert answered["slowest"] < MOST_SECONDS_FOR_ONE_REQUEST


@pytest.fixture
def exporters_and_connections_started(monkeypatch) -> list[str]:
    """Each OTLP exporter made and each gRPC connection opened, kept here instead of made."""
    from opentelemetry.exporter.otlp.proto.grpc import _log_exporter, exporter, trace_exporter

    started: list[str] = []

    def keep(what_started: str, in_its_place=None):
        return lambda *args, **kwargs: started.append(what_started) or in_its_place

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", keep("exporter"))
    monkeypatch.setattr(
        _log_exporter, "OTLPLogExporter", keep("log exporter", InMemoryLogRecordExporter())
    )
    monkeypatch.setattr(exporter, "insecure_channel", keep("insecure_channel"))
    monkeypatch.setattr(exporter, "secure_channel", keep("secure_channel"))
    return started


@pytest.mark.parametrize("address", [None, "", "   "], ids=["none", "empty", "spaces"])
def test_with_no_node_collector_address_the_app_starts_no_exporter_and_tries_no_connection(
    exporters_and_connections_started, address
):
    assert not telemetry.configure_telemetry(
        None, node_collector_endpoint=address, environment="production"
    )

    assert exporters_and_connections_started == []
    assert not hasattr(mssql_python.connect, "__wrapped__")


@pytest.fixture
def azure_monitor_asked(
    monkeypatch, exporters_and_connections_started, telemetry_set_up_undone_afterwards
) -> dict:
    """The monitor library replaced by a stand-in that keeps what it was asked. The database
    driver's connect is put back as it was afterwards, and the span processors are shut down."""
    asked: dict = {}
    monkeypatch.setattr(
        "azure.monitor.opentelemetry.configure_azure_monitor",
        lambda **options: asked.update(options),
    )
    connect = mssql_python.connect
    yield asked
    mssql_python.connect = connect
    for processor in asked.get("span_processors", []):
        processor.shutdown()


def test_with_no_node_collector_address_azure_monitor_is_asked_exactly_as_before(
    azure_monitor_asked, exporters_and_connections_started
):
    assert telemetry.configure_telemetry(
        CONNECTION_STRING, node_collector_endpoint="", environment="production"
    )

    assert sorted(azure_monitor_asked) == [
        "connection_string",
        "instrumentation_options",
        "logger_name",
        "sampling_ratio",
        "span_processors",
    ]
    assert [type(processor) for processor in azure_monitor_asked["span_processors"]] == [
        telemetry._OutgoingCallQueryTextRemovingSpanProcessor
    ]
    assert exporters_and_connections_started == []
    assert not hasattr(mssql_python.connect, "__wrapped__")


def test_beside_azure_monitor_the_node_collector_gets_every_span_of_the_same_tracer(
    monkeypatch, azure_monitor_asked
):
    made: list[str] = []
    monkeypatch.setattr(
        telemetry,
        "build_node_collector_span_processor",
        lambda endpoint: made.append(endpoint) or BatchSpanProcessor(InMemorySpanExporter()),
    )

    assert telemetry.configure_telemetry(
        CONNECTION_STRING, node_collector_endpoint=AWS_NODE_COLLECTOR, environment="staging"
    )

    assert made == [AWS_NODE_COLLECTOR]
    assert [type(processor) for processor in azure_monitor_asked["span_processors"]] == [
        telemetry._OutgoingCallQueryTextRemovingSpanProcessor,
        BatchSpanProcessor,
    ]
    assert azure_monitor_asked["sampling_ratio"] == 1.0
    resource = azure_monitor_asked["resource"].attributes
    assert (resource["service.name"], resource["deployment.environment"]) == (
        SERVICE_NAME,
        "staging",
    )


def test_the_node_collector_address_comes_from_otel_exporter_otlp_endpoint(monkeypatch):
    assert Settings().node_collector_endpoint is None

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", AWS_NODE_COLLECTOR)

    assert Settings().node_collector_endpoint == AWS_NODE_COLLECTOR


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        # The database check's own call: each setting by the driver's name.
        ((), {"server": "tcp:sql.example.com,1433", "database": "orders", "pwd": "secret"}),
        # A connection string in the form EngineeringOps writes.
        ((DATABASE_CONNECTION_STRING,), {}),
        ((), {"connection_str": DATABASE_CONNECTION_STRING}),
    ],
    ids=["settings by name", "connection string", "connection string by name"],
)
def test_the_database_span_names_the_server_its_port_and_the_database_only(args, kwargs):
    assert node_collector.read_server_and_database(args, kwargs) == {
        "host": "sql.example.com",
        "port": 1433,
        "database": "orders",
    }


def test_a_named_instance_with_no_port_is_named_by_its_server():
    assert node_collector.read_server_and_database(
        ("Server=sql.example.com\\orders;Database=orders;UID=orders-app;PWD=secret",), {}
    ) == {"host": "sql.example.com", "database": "orders"}


@pytest.fixture
def database_calls_recorded(monkeypatch) -> InMemorySpanExporter:
    """The driver's connect answering as a database that answers would, and the spans kept here.
    The connect is put back as it was afterwards."""
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: tracer_provider)

    class StandInConnection:
        def cursor(self):
            return self

        def execute(self, statement, *args):
            return self

    monkeypatch.setattr(mssql_python, "connect", lambda *args, **kwargs: StandInConnection())
    return spans


def test_setting_up_the_database_spans_twice_still_makes_one_span_a_statement(
    database_calls_recorded,
):
    node_collector.instrument_database_calls()
    node_collector.instrument_database_calls()

    mssql_python.connect(server="tcp:sql.example.com,1433", database="orders").cursor().execute(
        "SELECT 1"
    )

    (span,) = database_calls_recorded.get_finished_spans()
    assert (span.name, span.kind) == ("SELECT", SpanKind.CLIENT)


def test_an_app_without_httpx_writes_no_error_line_as_it_starts(monkeypatch, caplog):
    # A new app's image holds no httpx: its instrumentation, asked to start, writes an error line.
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor

    find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args: None if name == "httpx" else find_spec(name, *args),
    )
    try:
        with caplog.at_level(logging.WARNING):
            node_collector.instrument_outgoing_calls_of_urllib_and_httpx()

        assert not HTTPXClientInstrumentor().is_instrumented_by_opentelemetry
        assert [record.getMessage() for record in caplog.records] == []
    finally:
        for instrumentor in (URLLibInstrumentor(), HTTPXClientInstrumentor()):
            if instrumentor.is_instrumented_by_opentelemetry:
                instrumentor.uninstrument()


@pytest.fixture
def tracer_set_up_for_the_node_collector_alone(monkeypatch, telemetry_set_up_undone_afterwards):
    """The tracer the app sets up for the process, kept here instead of made the process's own, so
    the other tests run without it. Its exporter never sends: no span is made, and the log lines
    go to a stand-in. The instrumentation it switches on is switched off afterwards, and the
    database driver's connect put back."""
    from opentelemetry.exporter.otlp.proto.grpc import _log_exporter
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor

    set_up: list = []
    monkeypatch.setattr(telemetry.trace, "set_tracer_provider", set_up.append)
    monkeypatch.setattr(
        _log_exporter, "OTLPLogExporter", lambda **options: InMemoryLogRecordExporter()
    )
    connect = mssql_python.connect
    yield set_up
    mssql_python.connect = connect
    for instrumentor in (URLLibInstrumentor(), HTTPXClientInstrumentor()):
        if instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.uninstrument()
    for tracer_provider in set_up:
        tracer_provider.shutdown()


def test_with_no_connection_string_the_app_keeps_every_span_for_the_node_collector_alone(
    tracer_set_up_for_the_node_collector_alone,
):
    assert telemetry.configure_telemetry(
        None, node_collector_endpoint=AWS_NODE_COLLECTOR, environment="qualityassurance"
    )

    (tracer_provider,) = tracer_set_up_for_the_node_collector_alone
    assert tracer_provider.sampler is ALWAYS_ON
    resource = tracer_provider.resource.attributes
    assert (resource["service.name"], resource["deployment.environment"]) == (
        SERVICE_NAME,
        "qualityassurance",
    )
    # The query text leaves each outgoing call's span before the span reaches the exporter.
    assert [
        type(processor) for processor in tracer_provider._active_span_processor._span_processors
    ] == [
        telemetry._OutgoingCallQueryTextRemovingSpanProcessor,
        node_collector.NodeCollectorSpanProcessor,
    ]
    assert hasattr(mssql_python.connect, "__wrapped__")
