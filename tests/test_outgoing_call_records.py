"""The calls the Azure Monitor library makes to its own settings address make no outgoing call
record: they are the library's, not the app's. The app's own outgoing calls, made with requests or
urllib3, still make one record each, without the query text of their address, as in the .NET and
Java templates; the call itself still goes out with its query. No call here leaves the test:
urllib3's last step, which opens the connection, answers in its place."""

import io
import json

import pytest
import requests
import urllib3
from azure.monitor.opentelemetry.exporter._constants import (
    _ONE_SETTINGS_CHANGE_URL,
    _ONE_SETTINGS_CONFIG_URL,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from app import telemetry

CONNECTION_STRING = "InstrumentationKey=00000000-0000-0000-0000-000000000000"

# The addresses the library asks for its settings, read from the library, with the query it adds,
# so a change of address in a later version of the library fails a test here.
MONITOR_LIBRARY_SETTINGS_CALLS = [
    f"{_ONE_SETTINGS_CHANGE_URL}?namespaces=python",
    f"{_ONE_SETTINGS_CONFIG_URL}?namespaces=python",
]

APP_CALL = "https://orders.example.com/v1/orders"

# The same call with a query, as an app may send one: a value it looks up by, and one it must not
# leave in a record.
APP_CALL_WITH_QUERY_TEXT = f"{APP_CALL}?customer=42&token=secret-in-query"


@pytest.fixture
def addresses_sent(monkeypatch) -> list[str]:
    """urllib3's last step, which opens the connection and sends the call, answers 200 in place of
    the server and keeps the address (path and query) each call was sent to."""
    sent: list[str] = []

    def answer_in_place_of_the_server(pool, connection, method, url, *args, **kwargs):
        sent.append(url)
        return urllib3.HTTPResponse(
            body=io.BytesIO(b"{}"),
            status=200,
            headers={"Content-Type": "application/json"},
            preload_content=False,
        )

    monkeypatch.setattr(
        urllib3.connectionpool.HTTPConnectionPool, "_make_request", answer_in_place_of_the_server
    )
    return sent


@pytest.fixture
def recording(monkeypatch, addresses_sent, telemetry_set_up_undone_afterwards):
    """Telemetry configured as the app does with a connection string, with a stand-in for the
    Azure Monitor distro that keeps what it was asked, and the records kept here instead of
    sent. The span processors the distro is given run here as the distro runs them."""
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: tracer_provider)
    asked: dict = {}
    monkeypatch.setattr(
        "azure.monitor.opentelemetry.configure_azure_monitor",
        lambda **options: asked.update(options),
    )

    assert telemetry.configure_telemetry(CONNECTION_STRING)
    for span_processor in asked.get("span_processors", []):
        tracer_provider.add_span_processor(span_processor)
    yield spans, asked


def call_with_requests(address: str) -> int:
    return requests.get(address, timeout=10).status_code


def call_with_urllib3(address: str) -> int:
    return urllib3.PoolManager().request("GET", address).status


CALLS_OF_THE_APP = pytest.mark.parametrize(
    "call", [call_with_requests, call_with_urllib3], ids=["requests", "urllib3"]
)


@pytest.mark.parametrize("address", MONITOR_LIBRARY_SETTINGS_CALLS)
def test_a_call_of_the_monitor_library_to_its_settings_makes_no_record(recording, address):
    spans, _ = recording

    assert requests.get(address, timeout=10).status_code == 200

    assert spans.get_finished_spans() == ()


def test_a_call_the_app_makes_with_requests_makes_one_record(recording):
    spans, _ = recording

    assert requests.get(APP_CALL, timeout=10).status_code == 200

    (record,) = spans.get_finished_spans()
    assert record.kind == SpanKind.CLIENT
    assert record.attributes["http.url"] == APP_CALL


def test_a_call_the_app_makes_with_urllib3_makes_one_record(recording):
    spans, _ = recording

    assert urllib3.PoolManager().request("GET", APP_CALL).status == 200

    (record,) = spans.get_finished_spans()
    assert record.kind == SpanKind.CLIENT
    assert record.attributes["http.url"] == APP_CALL


@CALLS_OF_THE_APP
def test_the_record_of_a_call_the_app_makes_holds_no_query_text(recording, call):
    spans, _ = recording

    assert call(APP_CALL_WITH_QUERY_TEXT) == 200

    (record,) = spans.get_finished_spans()
    assert record.kind == SpanKind.CLIENT
    assert record.attributes["http.url"] == APP_CALL
    assert "secret-in-query" not in json.dumps(dict(record.attributes))


@CALLS_OF_THE_APP
def test_the_record_of_a_call_keeps_its_method_and_answer_without_the_query_text(recording, call):
    spans, _ = recording

    call(APP_CALL_WITH_QUERY_TEXT)

    (record,) = spans.get_finished_spans()
    assert record.name == "GET"
    assert record.attributes["http.method"] == "GET"
    assert record.attributes["http.status_code"] == 200


@CALLS_OF_THE_APP
def test_a_call_the_app_makes_still_goes_out_with_its_query_text(recording, addresses_sent, call):
    call(APP_CALL_WITH_QUERY_TEXT)

    assert addresses_sent == ["/v1/orders?customer=42&token=secret-in-query"]


def test_the_monitor_library_leaves_the_records_of_requests_and_calls_to_the_app(recording):
    # If the library set these up first, the app's own set-up would be skipped, and with it what
    # the app leaves out of the records: the health addresses, the query text, the library's calls.
    _, asked = recording

    assert asked["instrumentation_options"] == {
        "fastapi": {"enabled": False},
        "requests": {"enabled": False},
        "urllib3": {"enabled": False},
    }
