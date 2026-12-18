"""The Azure SDK writes only its warnings and errors to the app log: at INFO it writes a line for
every send to App Insights and every live metrics check, several a second. The app's own INFO
lines, and uvicorn's, are kept."""

import logging

import pytest

from app.config import Settings
from app.logging_config import configure_logging

# Loggers that wrote INFO lines into the app log of a new app with telemetry configured.
AZURE_SDK_LOGGERS = [
    "azure.core.pipeline.policies.http_logging_policy",
    "azure.monitor.opentelemetry.exporter.export._base",
    "azure.monitor.opentelemetry.exporter._quickpulse._manager",
]


class Sink(logging.Handler):
    """Stands in for the app log's sinks: keeps the logger and level of every line that arrives."""

    def __init__(self) -> None:
        super().__init__()
        self.arrived: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.arrived.append((record.name, record.levelname))


@pytest.fixture
def app_log():
    """Sets up the app log at a given level, as the app does at start, with a sink beside its
    sinks. Afterwards the log is put back as it was for the other tests."""
    root = logging.getLogger()
    handlers_before, level_before = root.handlers[:], root.level
    azure_level_before = logging.getLogger("azure").level

    def set_up(log_level: str) -> Sink:
        configure_logging(
            Settings(environment="production", log_level=log_level, log_file_enabled=False)
        )
        sink = Sink()
        root.addHandler(sink)
        return sink

    yield set_up
    root.handlers = handlers_before
    root.setLevel(level_before)
    logging.getLogger("azure").setLevel(azure_level_before)


@pytest.mark.parametrize("name", AZURE_SDK_LOGGERS)
def test_an_azure_sdk_info_line_stays_out_of_the_app_log(app_log, name):
    sink = app_log("info")

    logging.getLogger(name).info("Transmission succeeded: Item received: 3. Items accepted: 3")

    assert sink.arrived == []


@pytest.mark.parametrize("name", AZURE_SDK_LOGGERS)
def test_an_azure_sdk_warning_or_error_still_reaches_the_app_log(app_log, name):
    sink = app_log("info")

    logging.getLogger(name).warning("Exporter is missing a valid region.")
    logging.getLogger(name).error("Transmission failed.")

    assert sink.arrived == [(name, "WARNING"), (name, "ERROR")]


def test_the_apps_own_info_lines_and_uvicorns_still_reach_the_app_log(app_log):
    sink = app_log("info")

    logging.getLogger("app.http").info("HTTP GET /v1/hello responded 200 in 1.2 ms")
    logging.getLogger("uvicorn.error").info("Application startup complete.")

    assert sink.arrived == [("app.http", "INFO"), ("uvicorn.error", "INFO")]


def test_a_higher_app_log_level_still_holds_back_the_azure_sdk_warnings(app_log):
    sink = app_log("error")

    logging.getLogger(AZURE_SDK_LOGGERS[0]).warning("Exporter is missing a valid region.")
    logging.getLogger(AZURE_SDK_LOGGERS[0]).error("Transmission failed.")

    assert sink.arrived == [(AZURE_SDK_LOGGERS[0], "ERROR")]
