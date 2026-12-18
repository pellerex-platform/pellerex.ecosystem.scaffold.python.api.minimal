"""Each call to the app makes one request record, as in the other templates: named for its method
and route, with its answer, without the query text, and none for the health addresses. The log
lines written while a call is served carry the same operation, so App Insights shows them with
its request."""

import json
import logging

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from app import telemetry
from app.middleware import HEALTH_PATHS


class OperationSink(logging.Handler):
    """Keeps the operation each log line was written in: the App Insights log handler reads the
    same, and gives the line that operation's id."""

    def __init__(self) -> None:
        super().__init__()
        self.arrived: list[tuple[str, int]] = []

    def emit(self, record: logging.LogRecord) -> None:
        operation = trace.get_current_span().get_span_context().trace_id
        self.arrived.append((record.getMessage(), operation))


CONNECTION_STRING = "InstrumentationKey=00000000-0000-0000-0000-000000000000"


@pytest.fixture
def spans(monkeypatch) -> InMemorySpanExporter:
    """The records the app makes, kept here instead of sent: stands in for the tracer the Azure
    Monitor distro sets up when the app has a connection string."""
    kept = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(kept))
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: tracer_provider)
    return kept


@pytest.fixture
def recording(build_app_with, spans):
    """The real app, built again and recording its requests as it does with a connection string,
    with the records kept here instead of sent, and a sink for the log lines of the app logger."""
    app = build_app_with()

    @app.get("/v1/fails")
    async def fails():
        raise RuntimeError("a fault in the app")

    telemetry.instrument_requests(app)
    sink = OperationSink()
    logging.getLogger("app").addHandler(sink)
    try:
        with TestClient(app, raise_server_exceptions=False) as test_client:
            yield test_client, spans, sink
    finally:
        logging.getLogger("app").removeHandler(sink)


def records_made(spans: InMemorySpanExporter) -> list[tuple[SpanKind, str]]:
    return [(span.kind, span.name) for span in spans.get_finished_spans()]


def test_a_call_makes_one_request_record_named_for_its_method_and_route(recording):
    test_client, spans, _ = recording

    response = test_client.get("/v1/hello")

    assert response.status_code == 200
    assert records_made(spans) == [(SpanKind.SERVER, "GET /v1/hello")]


@pytest.mark.parametrize(
    ("method", "path", "body", "answer"),
    [
        ("GET", "/v1/hello", None, 200),
        ("POST", "/v1/echo", b'{"name": "tezt"}', 200),
        ("POST", "/v1/echo", b'{"name": ""}', 422),
        ("POST", "/v1/echo", b"{not json", 422),
        ("GET", "/does-not-exist", None, 404),
        ("DELETE", "/v1/hello", None, 405),
        ("GET", "/v1/fails", None, 500),
    ],
)
def test_the_request_record_holds_the_answer_the_caller_got(recording, method, path, body, answer):
    test_client, spans, _ = recording

    response = test_client.request(
        method, path, content=body, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == answer
    (record,) = spans.get_finished_spans()
    assert record.kind == SpanKind.SERVER
    assert record.attributes["http.status_code"] == answer


def test_no_request_record_holds_the_query_text(recording):
    test_client, spans, _ = recording

    test_client.get("/v1/hello?name=tezt&token=secret-in-query")

    (record,) = spans.get_finished_spans()
    assert record.attributes["http.url"] == "http://testserver/v1/hello"
    assert "secret-in-query" not in json.dumps(dict(record.attributes))


@pytest.mark.parametrize("path", sorted(HEALTH_PATHS))
def test_a_call_to_a_health_address_makes_no_request_record(recording, path):
    test_client, spans, _ = recording

    assert test_client.get(path).status_code == 200
    assert test_client.get(f"{path}?probe=1").status_code == 200

    assert records_made(spans) == []


def test_an_address_that_only_begins_like_a_health_address_is_recorded(recording):
    test_client, spans, _ = recording

    test_client.get("/health/live/more")
    test_client.get("/v1/health/live")

    assert records_made(spans) == [(SpanKind.SERVER, "GET"), (SpanKind.SERVER, "GET")]


def test_the_request_line_is_written_in_the_operation_of_its_request_record(recording):
    test_client, spans, sink = recording

    test_client.get("/v1/hello")

    (record,) = spans.get_finished_spans()
    request_line = [op for message, op in sink.arrived if message.startswith("HTTP GET /v1/hello")]
    assert request_line == [record.context.trace_id]
    assert record.context.trace_id != 0


def test_an_app_with_a_connection_string_records_its_requests(
    build_app_with, spans, monkeypatch, outgoing_call_instrumentation_removed_afterwards
):
    monkeypatch.setattr(
        "azure.monitor.opentelemetry.configure_azure_monitor", lambda **options: None
    )
    app = build_app_with(AZURE_APP_INSIGHTS_CONNECTION_STRING=CONNECTION_STRING)

    with TestClient(app) as test_client:
        test_client.get("/v1/hello")

    assert records_made(spans) == [(SpanKind.SERVER, "GET /v1/hello")]


def test_an_app_without_a_connection_string_records_no_request(build_app_with, spans):
    app = build_app_with()

    with TestClient(app) as test_client:
        test_client.get("/v1/hello")

    assert records_made(spans) == []


def test_a_call_the_sampling_leaves_out_passes_the_query_text_removal_without_an_error():
    # The sampling gives such a call a span that records nothing and has no attributes to read,
    # so reading them would raise.
    telemetry._remove_query_text(trace.INVALID_SPAN, {})
