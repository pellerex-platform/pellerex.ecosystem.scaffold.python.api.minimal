"""A new app sends its log lines to its shard's node collector, as it sends its traces, when the
shard names one (plan step 1534): each line once, as Application Insights gets it, with the name of
its request in RequestOperation. No call is larger than the collector takes, a collector that does
not answer slows and fails no request, and the app still stops in time.

The collector is stood in for by a real gRPC server in the test. The app runs in a process of its
own, because it sets up the telemetry of its whole process once, and what it still holds is sent as
that process ends, as in a pod that stops."""

import json
import threading
from collections import Counter
from concurrent import futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grpc
import pytest
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2, logs_service_pb2_grpc
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

from app.logging_config import SERVICE_NAME
from tests.test_traces_to_the_node_collector import (
    DATABASE_CONNECTION_STRING,
    MOST_SECONDS_FOR_ONE_REQUEST,
    run_in_a_process_of_its_own,
)

# The most the real collector takes in one call (measured on 25 Dec 2026). The stand-in refuses a
# larger one whole, as the real one does.
MOST_BYTES_IN_ONE_CALL = 4 * 1024 * 1024

MOST_RECORDS_IN_ONE_CALL = 50

# The names the portal's Logs page reads on a request line, as Application Insights holds them.
NAMES_ON_A_REQUEST_LINE = {
    "StatusCode",
    "RequestMethod",
    "RequestPath",
    "Elapsed",
    "CorrelationId",
    "Environment",
    "UserAgent",
    "ClientIPAddress",
    "ClientPort",
    "Port",
    "MachineName",
    "logger_name",
}


class StandInCollector:
    """A gRPC server on this computer that takes traces and log lines, and keeps each call's records
    and size. It can refuse the call that brings one line, or take every call and never answer."""

    def __init__(self, line_to_refuse: str | None = None, never_answers: bool = False) -> None:
        self.line_calls: list[tuple[int, list[dict]]] = []
        self.span_calls: list[tuple[int, list[dict]]] = []
        self._may_answer = threading.Event()
        if not never_answers:
            self._may_answer.set()
        stand_in = self

        class Logs(logs_service_pb2_grpc.LogsServiceServicer):
            def Export(self, request, context):
                lines = read_lines(request)
                if line_to_refuse in [line["text"] for line in lines]:
                    context.abort(grpc.StatusCode.INVALID_ARGUMENT, "refused by the stand-in")
                stand_in.line_calls.append((request.ByteSize(), lines))
                stand_in._may_answer.wait()
                return logs_service_pb2.ExportLogsServiceResponse()

        class Traces(trace_service_pb2_grpc.TraceServiceServicer):
            def Export(self, request, context):
                stand_in.span_calls.append((request.ByteSize(), read_spans(request)))
                stand_in._may_answer.wait()
                return trace_service_pb2.ExportTraceServiceResponse()

        self._server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=4),
            options=[("grpc.max_receive_message_length", MOST_BYTES_IN_ONE_CALL)],
        )
        logs_service_pb2_grpc.add_LogsServiceServicer_to_server(Logs(), self._server)
        trace_service_pb2_grpc.add_TraceServiceServicer_to_server(Traces(), self._server)
        self.address = f"http://127.0.0.1:{self._server.add_insecure_port('127.0.0.1:0')}"

    def __enter__(self) -> "StandInCollector":
        self._server.start()
        return self

    def __exit__(self, *_) -> None:
        self._may_answer.set()
        self._server.stop(grace=None)

    @property
    def lines(self) -> list[dict]:
        return [line for _, lines in self.line_calls for line in lines]

    @property
    def spans(self) -> list[dict]:
        return [span for _, spans in self.span_calls for span in spans]


def read_attributes(record) -> dict:
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in record.attributes}


def read_lines(request) -> list[dict]:
    return [
        {
            "text": line.body.string_value,
            "level": line.severity_text,
            "trace_id": line.trace_id.hex(),
            "span_id": line.span_id.hex(),
            "attributes": read_attributes(line),
            "resource": read_attributes(resource_logs.resource),
        }
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
        for line in scope_logs.log_records
    ]


def read_spans(request) -> list[dict]:
    return [
        {
            "name": span.name,
            "trace_id": span.trace_id.hex(),
            "span_id": span.span_id.hex(),
            "attributes": read_attributes(span),
            "events": [read_attributes(event) for event in span.events],
            "event_names": [event.name for event in span.events],
        }
        for resource_spans in request.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    ]


class StandInHttpServer:
    """A service the app calls, which answers every call, and the monitor Application Insights
    records are sent to, which keeps every record."""

    def __init__(self) -> None:
        self.monitor_records: list[dict] = []
        stand_in = self

        class Answer(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if "track" in self.path:
                    records = json.loads(body)
                    stand_in.monitor_records.extend(
                        records if isinstance(records, list) else [records]
                    )
                self.do_GET()

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        self.address = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "StandInHttpServer":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_) -> None:
        self._server.shutdown()
        self._server.server_close()

    def as_the_monitor(self) -> dict[str, str]:
        """The setting that has the app send its records here as to Application Insights."""
        return {
            "AZURE_APP_INSIGHTS_CONNECTION_STRING": (
                "InstrumentationKey=00000000-0000-0000-0000-000000000000;"
                f"IngestionEndpoint={self.address}/;LiveEndpoint={self.address}/"
            )
        }


# What every script below starts with: the app's console is kept instead of printed, and printed as
# JSON as the very last step of the process, after everything it still holds has been sent, with
# how long that took. It is registered before the app is set up, and such steps run last to first.
KEEP_THE_CONSOLE = """
import atexit, io, json, logging, sys, time

console = io.StringIO()
sys.stdout = console
ended = {}


def report():
    took = time.monotonic() - ended["at"] if ended else None
    print(json.dumps({"console": console.getvalue(), "stopping_took": took}), file=sys.__stdout__)


atexit.register(report)
"""

# The app answers calls that write lines, call a service, read the database, and fail. The SQL
# Server driver stands in for a database that answers.
SERVE_ONE_OF_EACH_KIND = (
    KEEP_THE_CONSOLE
    + """
service_address, connection_string = sys.argv[1:]

import mssql_python


class StandInDatabase:
    def cursor(self):
        return self

    def execute(self, statement, *args):
        return self


mssql_python.connect = lambda *args, **kwargs: StandInDatabase()

import requests
from fastapi.testclient import TestClient
from app.main import app

logger = logging.getLogger("app.orders")


@app.get("/v1/orders/{order_id}")
def read_order(order_id: str):
    logger.debug("below the lowest level")
    logger.info("order read", extra={"OrderKind": "tezt"})
    requests.get(f"{service_address}/stock/7?token=secret-in-query", timeout=10)
    mssql_python.connect(connection_string).cursor().execute("SELECT 1")
    try:
        raise ValueError("no such order")
    except ValueError:
        logger.exception("order not read")
    return {}


@app.get("/v1/fails")
def fails():
    raise RuntimeError("a fault in the app")


def healthy():
    logger.info("asked whether healthy")
    requests.get(f"{service_address}/while-healthy", timeout=10)
    return True


with TestClient(app, raise_server_exceptions=False) as client:
    order = client.get("/v1/orders/42", headers={"X-Correlation-Id": "order-call"})
    assert order.status_code == 200
    assert client.get("/does-not-exist/42").status_code == 404
    assert client.get("/v1/fails").status_code == 500
    app.state.health_tester.healthy = healthy
    assert client.get("/health/live").status_code == 200
"""
)


@pytest.fixture(scope="module", params=["alone", "beside Azure Monitor"])
def served(request, tmp_path_factory):
    """What one run of the app sent: to the collector, to the monitor, and to its own console."""
    with StandInCollector() as collector, StandInHttpServer() as http_server:
        beside = request.param != "alone"
        run = run_in_a_process_of_its_own(
            SERVE_ONE_OF_EACH_KIND,
            tmp_path_factory.mktemp("monitor-library"),
            http_server.address,
            DATABASE_CONNECTION_STRING,
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.address,
            **(http_server.as_the_monitor() if beside else {}),
        )
        yield collector, http_server.monitor_records, run["console"]


def line_starting(lines: list[dict], start: str) -> dict:
    (line,) = [line for line in lines if line["text"].startswith(start)]
    return line


def test_a_line_written_in_a_request_arrives_once_with_all_that_names_it(served):
    collector, _, _ = served

    line = line_starting(collector.lines, "order read")

    (request_span,) = [
        span for span in collector.spans if span["name"] == "GET /v1/orders/{order_id}"
    ]
    assert line["level"] == "INFO"
    assert (line["trace_id"], line["span_id"]) == (
        request_span["trace_id"],
        request_span["span_id"],
    )
    assert line["resource"]["service.name"] == SERVICE_NAME
    assert line["resource"]["deployment.environment"] == "production"
    assert line["attributes"] == {
        "OrderKind": "tezt",
        "CorrelationId": "order-call",
        "logger_name": "app.orders",
        "RequestOperation": "GET /v1/orders/{order_id}",
    }


def test_the_request_line_carries_every_name_the_logs_page_reads(served):
    collector, _, _ = served

    line = line_starting(collector.lines, "HTTP GET /v1/orders/42 responded 200")

    assert set(line["attributes"]) == NAMES_ON_A_REQUEST_LINE | {"RequestOperation"}
    assert line["attributes"]["RequestPath"] == "/v1/orders/42"


def test_the_request_and_its_calls_out_and_to_the_database_carry_the_same_name_as_its_lines(served):
    collector, _, _ = served
    line = line_starting(collector.lines, "order read")

    names = {
        span["name"]: span["attributes"].get("RequestOperation")
        for span in collector.spans
        if span["trace_id"] == line["trace_id"]
    }

    assert names == {
        name: "GET /v1/orders/{order_id}" for name in ("GET /v1/orders/{order_id}", "GET", "SELECT")
    }


def test_a_call_that_matches_no_route_is_named_by_its_method_alone(served):
    collector, _, _ = served

    line = line_starting(collector.lines, "HTTP GET /does-not-exist/42")

    assert line["attributes"]["RequestOperation"] == "GET"


def test_the_line_that_says_a_request_failed_carries_its_name_and_the_error(served):
    collector, _, _ = served

    line = line_starting(collector.lines, "Unhandled error on GET /v1/fails")

    assert line["level"] == "ERROR"
    assert line["attributes"]["RequestOperation"] == "GET /v1/fails"
    request_line = line_starting(collector.lines, "HTTP GET /v1/fails responded 500")
    assert line["attributes"]["CorrelationId"] == request_line["attributes"]["CorrelationId"]
    assert line["attributes"]["exception.type"] == "RuntimeError"


def test_a_caught_error_that_is_logged_arrives_with_its_type_message_and_stack(served):
    collector, _, _ = served

    attributes = line_starting(collector.lines, "order not read")["attributes"]

    assert attributes["exception.type"] == "ValueError"
    assert attributes["exception.message"] == "no such order"
    assert attributes["exception.stacktrace"].startswith("Traceback (most recent call last):")
    assert attributes["exception.stacktrace"].endswith("ValueError: no such order\n")


def test_a_line_and_a_call_out_made_while_a_health_call_is_answered_carry_its_name(served):
    collector, _, _ = served

    line = line_starting(collector.lines, "asked whether healthy")

    (call_out,) = [
        span
        for span in collector.spans
        if span["attributes"].get("http.url", "").endswith("/while-healthy")
    ]
    assert line["attributes"]["RequestOperation"] == "GET /health/live"
    assert call_out["attributes"]["RequestOperation"] == "GET /health/live"


def test_a_line_written_outside_a_request_arrives_without_a_request_name(served):
    collector, _, _ = served

    for start in ("Starting up", "Health test passed", "Shutting down"):
        line = line_starting(collector.lines, start)
        assert "RequestOperation" not in line["attributes"]
        assert line["trace_id"] == ""


def test_a_line_below_the_lowest_level_does_not_arrive(served):
    collector, _, _ = served

    assert "below the lowest level" not in json.dumps(collector.lines)


def test_no_line_and_no_span_holds_query_text_or_the_database_sign_in(served):
    collector, _, _ = served

    sent = json.dumps([collector.lines, collector.spans])

    for secret in ("secret-in-query", "secret-p4ssword", "orders-app"):
        assert secret not in sent


def test_the_collector_gets_each_line_the_app_logger_wrote_once_and_no_other(served):
    # The console gets the lines of every logger: the app's and, for one, uvicorn's and the
    # libraries'. The lines written before the sending is set up are not sent.
    collector, _, console = served
    written = [json.loads(line) for line in console.splitlines()]
    written_by_the_app = Counter(
        line["msg"]
        for line in written
        if line["logger"].split(".")[0] == "app" and "not configured" not in line["msg"]
    )

    assert Counter(line["text"] for line in collector.lines) == written_by_the_app


def test_the_console_does_not_hold_the_new_name(served):
    _, _, console = served

    assert "order read" in console
    assert "RequestOperation" not in console


@pytest.mark.parametrize("served", ["beside Azure Monitor"], indirect=True)
def test_beside_azure_monitor_each_line_goes_to_both_once_and_azures_is_as_it_was(served):
    collector, monitor_records, _ = served
    lines_at_azure = [
        record["data"]["baseData"]
        for record in monitor_records
        if record["data"]["baseType"] in ("MessageData", "ExceptionData")
        # An error on a request's own record makes a record too, which is no line.
        and "logger_name" in (record["data"]["baseData"].get("properties") or {})
    ]

    texts_at_azure = Counter(
        line.get("message") or line["exceptions"][0]["message"] for line in lines_at_azure
    )

    assert texts_at_azure == Counter(line["text"] for line in collector.lines)
    assert "RequestOperation" not in json.dumps(monitor_records)


# The second line is written wrongly: its value does not fit its text.
WRITE_A_WRONG_LINE = (
    KEEP_THE_CONSOLE
    + """
from fastapi.testclient import TestClient
from app.main import app

logger = logging.getLogger("app.orders")


@app.get("/v1/writes-a-wrong-line")
def writes_a_wrong_line():
    logger.info("line before")
    logger.info("%d orders", "seven")
    logger.info("line after")
    return {}


assert TestClient(app).get("/v1/writes-a-wrong-line").status_code == 200
"""
)


@pytest.mark.parametrize(
    "places",
    [{"node collector"}, {"Azure Monitor"}, {"node collector", "Azure Monitor"}],
    ids=["node collector", "Azure Monitor", "both"],
)
def test_a_wrongly_written_line_fails_no_request_and_loses_no_other_line(tmp_path, places):
    with StandInCollector() as collector, StandInHttpServer() as http_server:
        settings = {}
        if "node collector" in places:
            settings["OTEL_EXPORTER_OTLP_ENDPOINT"] = collector.address
        if "Azure Monitor" in places:
            settings.update(http_server.as_the_monitor())
        run_in_a_process_of_its_own(WRITE_A_WRONG_LINE, tmp_path, **settings)

    texts = {
        "node collector": [line["text"] for line in collector.lines],
        "Azure Monitor": [
            record["data"]["baseData"]["message"]
            for record in http_server.monitor_records
            if record["data"]["baseType"] == "MessageData"
        ],
    }
    for place, arrived in texts.items():
        expected = ["line before", "line after"] if place in places else []
        assert [text for text in arrived if text.startswith("line ")] == expected


def test_azure_monitor_gets_each_line_in_the_format_its_own_setting_asks_for(tmp_path):
    with StandInHttpServer() as http_server:
        run_in_a_process_of_its_own(
            WRITE_A_WRONG_LINE,
            tmp_path,
            PYTHON_APPLICATIONINSIGHTS_LOGGING_FORMAT="%(levelname)s: %(message)s",
            **http_server.as_the_monitor(),
        )

    texts = [
        record["data"]["baseData"]["message"]
        for record in http_server.monitor_records
        if record["data"]["baseType"] == "MessageData"
    ]
    assert [text for text in texts if text.startswith("INFO: line ")] == [
        "INFO: line before",
        "INFO: line after",
    ]


# Each error's stack holds its message, so it is longer than 40,000 characters. Each kind of record
# is written all at once, faster than it is sent, so the calls fill up.
WRITE_A_BURST_OF_ERRORS = (
    KEEP_THE_CONSOLE
    + """
from opentelemetry import trace
from app import main

logger = logging.getLogger("app.orders")
tracer = trace.get_tracer("burst")

for number in range(512):
    try:
        raise ValueError("x" * 40_000)
    except ValueError as error:
        if sys.argv[1] == "lines":
            logger.exception("order %d not read", number)
        else:
            with tracer.start_as_current_span(f"order {number}") as span:
                span.record_exception(error)
"""
)


@pytest.mark.parametrize(
    ("kind", "pod_settings"),
    [
        ("lines", {}),
        ("spans", {}),
        # A pod can ask for more records in one call, and does not get them.
        ("lines", {"OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "512"}),
        ("spans", {"OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "512"}),
    ],
    ids=["lines", "spans", "lines, pod asks for more", "spans, pod asks for more"],
)
def test_512_errors_in_a_row_with_long_stacks_all_arrive_in_calls_the_collector_takes(
    tmp_path, kind, pod_settings
):
    with StandInCollector() as collector:
        run_in_a_process_of_its_own(
            WRITE_A_BURST_OF_ERRORS,
            tmp_path,
            kind,
            LOG_LEVEL="error",
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.address,
            **pod_settings,
        )

    if kind == "lines":
        calls = collector.line_calls
        arrived = {line["text"]: line["attributes"] for line in collector.lines}
        expected = {f"order {number} not read" for number in range(512)}
    else:
        calls = collector.span_calls
        arrived = {span["name"]: span["events"][0] for span in collector.spans}
        expected = {f"order {number}" for number in range(512)}
    assert set(arrived) == expected
    assert sum(len(records) for _, records in calls) == 512
    assert max(size for size, _ in calls) <= MOST_BYTES_IN_ONE_CALL
    assert max(len(records) for _, records in calls) == MOST_RECORDS_IN_ONE_CALL
    for attributes in arrived.values():
        assert len(attributes["exception.stacktrace"].encode()) == 32_768
        assert attributes["exception.stacktrace"].endswith("[cut]")
        assert len(attributes["exception.message"].encode()) == 4_096


# The records wait long enough to leave in one call, as the process ends.
SEND_IN_ONE_CALL = {"OTEL_BLRP_SCHEDULE_DELAY": "60000", "OTEL_BSP_SCHEDULE_DELAY": "60000"}

# Half of a character pair, as a file name or a caller's text can hold, beside ordinary records.
WRITE_BROKEN_CHARACTERS = (
    KEEP_THE_CONSOLE
    + """
from fastapi.testclient import TestClient
from opentelemetry import trace
from app.main import app

logger = logging.getLogger("app.orders")
tracer = trace.get_tracer("broken")

logger.info("ordinary line before")
logger.info("half a pair \\ud800 in the text", extra={"Customer": "half a pair \\ud800"})
logger.info("ordinary line after")
with tracer.start_as_current_span("ordinary span before"):
    pass
with tracer.start_as_current_span("half a pair \\ud800 in the name") as span:
    span.set_attribute("Customer", "half a pair \\ud800")
    span.record_exception(ValueError("half a pair \\ud800"))
    span.add_event("half a pair \\ud800")
    span.set_status(trace.Status(trace.StatusCode.ERROR, "half a pair \\ud800"))
with tracer.start_as_current_span("ordinary span after"):
    pass
client = TestClient(app)
assert client.get("/v1/%ff").status_code == 404
"""
)


@pytest.fixture(scope="module")
def sent_with_broken_characters(tmp_path_factory):
    with StandInCollector() as collector:
        run_in_a_process_of_its_own(
            WRITE_BROKEN_CHARACTERS,
            tmp_path_factory.mktemp("monitor-library"),
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.address,
            **SEND_IN_ONE_CALL,
        )
    return collector


def test_a_line_with_a_broken_character_arrives_readable_and_so_does_every_line_beside_it(
    sent_with_broken_characters,
):
    ((_, lines),) = sent_with_broken_characters.line_calls

    texts = [line["text"] for line in lines]
    assert texts[-4:-1] == [
        "ordinary line before",
        "half a pair \ufffd in the text",
        "ordinary line after",
    ]
    assert texts[-1].startswith("HTTP GET /v1/\ufffd responded 404")
    assert lines[-3]["attributes"]["Customer"] == "half a pair \ufffd"
    # Every text is one UTF-8 can carry.
    json.dumps(lines, ensure_ascii=False).encode("utf-8")


def test_a_span_with_a_broken_character_arrives_readable_and_so_does_every_span_beside_it(
    sent_with_broken_characters,
):
    ((_, spans),) = sent_with_broken_characters.span_calls

    assert [span["name"] for span in spans] == [
        "ordinary span before",
        "half a pair \ufffd in the name",
        "ordinary span after",
        "GET",
    ]
    assert spans[1]["attributes"]["Customer"] == "half a pair \ufffd"
    assert spans[1]["events"][0]["exception.message"] == "half a pair \ufffd"
    assert spans[1]["event_names"] == ["exception", "half a pair \ufffd"]
    json.dumps(spans, ensure_ascii=False).encode("utf-8")


# The call that brings the app's first line is refused, which makes the library write a line of its
# own. The app's next line goes out in a later call.
WRITE_WHILE_THE_COLLECTOR_REFUSES = (
    KEEP_THE_CONSOLE
    + """
from app import main

logger = logging.getLogger("app.orders")
logger.info("sent in the refused call")
deadline = time.monotonic() + 20
while "Failed to export" not in console.getvalue() and time.monotonic() < deadline:
    time.sleep(0.02)
logger.info("sent after the refused call")
"""
)


def test_the_librarys_own_message_about_a_failed_send_is_never_sent_to_the_collector(tmp_path):
    with StandInCollector(line_to_refuse="sent in the refused call") as collector:
        run = run_in_a_process_of_its_own(
            WRITE_WHILE_THE_COLLECTOR_REFUSES,
            tmp_path,
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.address,
            OTEL_BLRP_SCHEDULE_DELAY="50",
        )

    # The line the app writes as it sets up the sending goes in the refused call, or in one of its
    # own before it when the machine is slow.
    texts = [line["text"] for line in collector.lines]
    texts = [text for text in texts if not text.startswith("Traces and log lines sent")]

    assert "Failed to export logs" in run["console"]
    assert texts == ["sent after the refused call"]


# Each call writes ten lines, so the queue, made small, is full at once. Each call is timed. The
# collector runs in the same process, which ends without waiting for the sends that hang.
ANSWER_WHILE_THE_COLLECTOR_HANGS = (
    KEEP_THE_CONSOLE
    + """
import os

from tests.test_log_lines_to_the_node_collector import StandInCollector

with StandInCollector(never_answers=True) as collector:
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = collector.address

    from fastapi.testclient import TestClient
    from app.main import app

    logger = logging.getLogger("app.orders")

    @app.get("/v1/writes-ten-lines")
    def writes_ten_lines():
        for number in range(10):
            logger.info("line %d", number)
        return {}

    slowest = 0.0
    client = TestClient(app)
    for _ in range(200):
        start = time.perf_counter()
        assert client.get("/v1/writes-ten-lines").status_code == 200
        slowest = max(slowest, time.perf_counter() - start)

    deadline = time.monotonic() + 20
    while not collector.line_calls and time.monotonic() < deadline:
        time.sleep(0.02)
    answered = {
        "console": console.getvalue(),
        "slowest": slowest,
        "lines_in_each_call": [len(lines) for _, lines in collector.line_calls],
    }
    print(json.dumps(answered), file=sys.__stdout__, flush=True)
    os._exit(0)
"""
)


def test_a_collector_that_never_answers_slows_and_fails_no_request_and_a_full_queue_drops_lines(
    tmp_path,
):
    answered = run_in_a_process_of_its_own(
        ANSWER_WHILE_THE_COLLECTOR_HANGS,
        tmp_path,
        OTEL_BLRP_SCHEDULE_DELAY="60000",
        OTEL_BLRP_MAX_QUEUE_SIZE="8",
        OTEL_BLRP_MAX_EXPORT_BATCH_SIZE="4",
        OTEL_BSP_MAX_QUEUE_SIZE="8",
        OTEL_BSP_MAX_EXPORT_BATCH_SIZE="4",
    )

    assert answered["slowest"] < MOST_SECONDS_FOR_ONE_REQUEST
    # The pod asks for at most four records in one call, and gets that. The long delay keeps fewer
    # than four from leaving before the first call is made.
    assert set(answered["lines_in_each_call"]) == {4}
    assert "Queue full, dropping Log." in answered["console"]


# How long one send waits for an answer in the test below.
ONE_SEND_SECONDS = 3

# One call's worth of lines and of spans is held, and nothing is on its way, when the app stops.
STOP_WHILE_THE_COLLECTOR_HANGS = (
    KEEP_THE_CONSOLE
    + """
from fastapi.testclient import TestClient
from app.main import app

with TestClient(app) as client:
    assert client.get("/v1/hello").status_code == 200
ended["at"] = time.monotonic()
"""
)


def test_lines_make_a_stopping_app_wait_no_longer_for_a_silent_collector_than_traces_alone(
    tmp_path,
):
    with StandInCollector(never_answers=True) as collector:
        run = run_in_a_process_of_its_own(
            STOP_WHILE_THE_COLLECTOR_HANGS,
            tmp_path,
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.address,
            OTEL_EXPORTER_OTLP_TIMEOUT=str(ONE_SEND_SECONDS),
            **SEND_IN_ONE_CALL,
        )

    # Both were on their way at the same time: one after the other would take two sends' time.
    assert (len(collector.line_calls), len(collector.span_calls)) == (1, 1)
    assert ONE_SEND_SECONDS - 1 < run["stopping_took"] < 2 * ONE_SEND_SECONDS - 1
