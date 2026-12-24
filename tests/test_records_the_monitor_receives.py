"""Every record a new app sends names the app it comes from, as in the Java and Go templates: App
Insights shows it as the record's cloud role, which the monitor library takes from the service
name, and without one every record says unknown_service:python. And the records of the app's
outgoing calls hold no query text, whichever library made the call. Checked on what the installed
library sends, set up as the app sets it up, to a stand-in for the monitor inside the test."""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import telemetry
from app.logging_config import SERVICE_NAME

ROOT = Path(__file__).parent.parent

CONNECTION_STRING = "InstrumentationKey=00000000-0000-0000-0000-000000000000"

# Run in a process of its own: the library sets up the telemetry of the whole process once and
# starts threads of its own, which the other tests must not run with. The stand-in for the monitor
# listens on this computer only and keeps every record it is sent. The app answers one call that
# calls out with requests, urllib3 and urllib, each with a query, and one that fails. Then the
# process ends, as a stopped app does: the library sends all it holds as it shuts down, its own
# counts of what it has sent included, and only then are the records printed as JSON.
SEND_ONE_OF_EACH_KIND = """
import atexit, json, os, threading, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

received = []


class StandInMonitor(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"[]")
        if "track" in self.path:
            received.extend(body if isinstance(body, list) else [body])
        self.do_GET()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")


server = ThreadingHTTPServer(("127.0.0.1", 0), StandInMonitor)
threading.Thread(target=server.serve_forever, daemon=True).start()
monitor = f"http://127.0.0.1:{server.server_address[1]}"
# Registered before the library sets up its own steps for the end of the process, so it runs
# after them, once the library has sent everything.
atexit.register(lambda: print(json.dumps({"monitor": monitor, "received": received}), flush=True))
os.environ["AZURE_APP_INSIGHTS_CONNECTION_STRING"] = (
    "InstrumentationKey=00000000-0000-0000-0000-000000000000;"
    f"IngestionEndpoint={monitor}/;LiveEndpoint={monitor}/"
)

import requests, urllib3
from fastapi.testclient import TestClient
from app.main import app


@app.get("/v1/calls-out")
def calls_out():
    requests.get(f"{monitor}/orders/42?token=secret-in-query", timeout=10)
    urllib3.PoolManager().request("GET", f"{monitor}/stock?token=secret-in-query")
    urllib.request.urlopen(f"{monitor}/prices?token=secret-in-query", timeout=10).close()
    return {}


@app.get("/v1/fails")
def fails():
    raise RuntimeError("a fault in the app")


with TestClient(app, raise_server_exceptions=False) as client:
    assert client.get("/v1/calls-out").status_code == 200
    assert client.get("/v1/fails").status_code == 500
"""

KIND_OF_RECORD = {
    "RequestData": "request",
    "RemoteDependencyData": "outgoing call",
    "MessageData": "log line",
    "ExceptionData": "exception",
    "MetricData": "metric",
}

# The library's own counts of what it has sent, which it sends to the app's monitor too, from a
# meter it makes itself (app/telemetry.py).
MONITOR_LIBRARY_OWN_COUNTS = {"Item_Success_Count", "Item_Drop_Count", "Item_Retry_Count"}


@pytest.fixture(scope="module")
def records_sent(tmp_path_factory) -> tuple[str, list[dict]]:
    """The stand-in's address and the records it was sent, from one run for the tests below."""
    environment = {
        # Without a name set by the test's own surroundings: the app names itself.
        **{name: value for name, value in os.environ.items() if name != "OTEL_SERVICE_NAME"},
        "PYTHONPATH": str(ROOT),
        "ENVIRONMENT": "production",
        "LOG_FILE_ENABLED": "false",
        # The library keeps the records it could not send in the temporary folder.
        "TMPDIR": str(tmp_path_factory.mktemp("monitor-library")),
        # No call to the library's settings address at Microsoft, and none of its usage reports to
        # Microsoft, from a test.
        "APPLICATIONINSIGHTS_CONTROLPLANE_DISABLED": "true",
        "APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL": "true",
    }
    run = subprocess.run(
        [sys.executable, "-c", SEND_ONE_OF_EACH_KIND],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    sent = json.loads(run.stdout.splitlines()[-1])
    return sent["monitor"], sent["received"]


def is_a_monitor_library_own_count(record: dict) -> bool:
    data = record["data"]
    return (
        data["baseType"] == "MetricData"
        and data["baseData"]["metrics"][0]["name"] in MONITOR_LIBRARY_OWN_COUNTS
    )


@pytest.fixture
def names_the_monitor_library_finds(monkeypatch, telemetry_set_up_undone_afterwards) -> list:
    """The monitor library replaced by a stand-in that keeps the app name it finds in
    OTEL_SERVICE_NAME when the app sets it up, where the library reads it."""
    found: list = []
    monkeypatch.setattr(
        "azure.monitor.opentelemetry.configure_azure_monitor",
        lambda **options: found.append(os.environ.get("OTEL_SERVICE_NAME")),
    )
    return found


def test_the_monitor_library_finds_the_app_name_when_it_is_set_up(names_the_monitor_library_finds):
    assert telemetry.configure_telemetry(CONNECTION_STRING)

    assert names_the_monitor_library_finds == [SERVICE_NAME]


def test_the_app_name_replaces_a_name_set_before(monkeypatch, names_the_monitor_library_finds):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "another-name")

    assert telemetry.configure_telemetry(CONNECTION_STRING)

    assert names_the_monitor_library_finds == [SERVICE_NAME]


def test_every_kind_of_record_the_app_sends_names_the_app_as_its_cloud_role(records_sent):
    _, received = records_sent

    roles = {
        (KIND_OF_RECORD.get(record["data"]["baseType"], "other"), record["tags"]["ai.cloud.role"])
        for record in received
    }
    assert roles == {(kind, SERVICE_NAME) for kind in KIND_OF_RECORD.values()}


def test_the_monitor_library_own_counts_of_what_it_sent_name_the_app_too(records_sent):
    _, received = records_sent

    own_counts = [record for record in received if is_a_monitor_library_own_count(record)]

    assert own_counts, "the library sent none of its own counts as it shut down"
    assert {record["tags"]["ai.cloud.role"] for record in own_counts} == {SERVICE_NAME}


def test_the_line_of_a_failed_request_carries_the_same_id_as_its_request_line(records_sent):
    _, received = records_sent
    ids = {
        line.get("message") or line["exceptions"][0]["message"]: line["properties"]["CorrelationId"]
        for line in (record["data"]["baseData"] for record in received)
        if "CorrelationId" in (line.get("properties") or {})
    }

    (request_line,) = [text for text in ids if text.startswith("HTTP GET /v1/fails responded 500")]
    assert ids["Unhandled error on GET /v1/fails"] == ids[request_line]


def test_no_outgoing_call_record_holds_the_query_text_whichever_library_made_the_call(
    records_sent,
):
    monitor, received = records_sent

    calls = sorted(
        (call["name"], call["data"], call["target"], call["resultCode"])
        for call in (
            record["data"]["baseData"]
            for record in received
            if record["data"]["baseType"] == "RemoteDependencyData"
        )
    )
    target = urlsplit(monitor).netloc
    assert calls == [
        ("GET /orders/42", f"{monitor}/orders/42", target, "200"),
        ("GET /prices", f"{monitor}/prices", target, "200"),
        ("GET /stock", f"{monitor}/stock", target, "200"),
    ]
    assert "secret-in-query" not in json.dumps(received)
