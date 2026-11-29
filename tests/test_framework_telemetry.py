"""FastAPI's own telemetry stays switched off. Since version 0.165 it records each request when a
tracer or a meter is set up, with the query string, so a new app would send more than it sent
before."""

import json

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

# The name FastAPI gives the spans and metrics it makes itself.
FRAMEWORK_SCOPE = "fastapi"


def test_request_makes_no_framework_span_or_metric_when_telemetry_is_set_up(client, monkeypatch):
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    metrics = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metrics])
    # Stand in for what the Azure Monitor distro sets up when the app has a connection string.
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: tracer_provider)
    monkeypatch.setattr("opentelemetry.metrics.get_meter_provider", lambda: meter_provider)

    response = client.get("/v1/hello?name=tezt")

    assert response.status_code == 200
    made = spans.get_finished_spans()
    assert [span.name for span in made if span.instrumentation_scope.name == FRAMEWORK_SCOPE] == []
    assert not any("url.query" in json.dumps(dict(span.attributes or {})) for span in made)
    recorded = metrics.get_metrics_data()
    scopes = [
        scope.scope.name
        for resource in (recorded.resource_metrics if recorded else [])
        for scope in resource.scope_metrics
    ]
    assert FRAMEWORK_SCOPE not in scopes
