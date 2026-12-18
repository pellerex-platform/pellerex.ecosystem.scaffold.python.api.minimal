"""A new app keeps the record of every call it answers: telemetry keeps every row. The monitor
library is told so, and the installed library, set up that way, keeps every trace of a burst, where
by default it keeps at most 5 a second."""

import os
import subprocess
import sys
from pathlib import Path

from app import telemetry

ROOT = Path(__file__).parent.parent

# A well-formed connection whose addresses are a closed port on this computer, so nothing the
# library sends leaves it.
CONNECTION_STRING = (
    "InstrumentationKey=00000000-0000-0000-0000-000000000000;"
    "IngestionEndpoint=http://127.0.0.1:9/;LiveEndpoint=http://127.0.0.1:9/"
)

BURST = 300

# Run in a process of its own: the library sets up the tracing of the whole process once and
# starts threads of its own, which the other tests must not run with. It prints how many of the
# burst's traces were kept, and leaves without waiting to send them.
TRACE_A_BURST = f"""
import os, sys
from opentelemetry import trace
from app.telemetry import configure_telemetry

assert configure_telemetry(sys.argv[1])
tracer = trace.get_tracer("burst")
kept = 0
for _ in range({BURST}):
    with tracer.start_as_current_span("call", kind=trace.SpanKind.SERVER) as span:
        kept += span.is_recording()
print(kept, flush=True)
os._exit(0)
"""


def test_the_monitor_library_is_told_to_keep_every_trace(
    monkeypatch, outgoing_call_instrumentation_removed_afterwards
):
    asked: dict = {}
    monkeypatch.setattr(
        "azure.monitor.opentelemetry.configure_azure_monitor",
        lambda **options: asked.update(options),
    )

    assert telemetry.configure_telemetry(CONNECTION_STRING)

    assert asked["sampling_ratio"] == 1.0


def test_the_installed_monitor_library_keeps_every_trace_of_a_burst(tmp_path):
    environment = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        # The library keeps the traces it could not send in the temporary folder.
        "TMPDIR": str(tmp_path),
        # No call to the library's settings address at Microsoft from a test.
        "APPLICATIONINSIGHTS_CONTROLPLANE_DISABLED": "true",
    }

    run = subprocess.run(
        [sys.executable, "-c", TRACE_A_BURST, CONNECTION_STRING],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert run.returncode == 0, run.stderr
    assert run.stdout.split()[-1] == str(BURST)
