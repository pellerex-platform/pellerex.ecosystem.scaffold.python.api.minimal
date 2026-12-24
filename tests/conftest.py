"""Shared test fixtures."""

import importlib
import logging
import os

# The app validates ENVIRONMENT at boot (PY-D21); set it before importing the app.
os.environ.setdefault("ENVIRONMENT", "development")

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings


@pytest.fixture
def client():
    # Importing inside the fixture keeps app import after the env var is set.
    from app.main import app

    # The context manager runs the lifespan startup/shutdown (exercises P10).
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def telemetry_set_up_undone_afterwards():
    """For a test that runs configure_telemetry, which sets up the whole process: it instruments
    the outgoing calls made with requests and urllib3, names the app in OTEL_SERVICE_NAME, and
    gives the app logger a handler that sends its lines to a node collector. All are undone after
    the test, so the other tests run without them."""
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor

    app_name_before = os.environ.get("OTEL_SERVICE_NAME")
    app_logger = logging.getLogger("app")
    handlers_before = app_logger.handlers[:]
    yield
    app_logger.handlers = handlers_before
    for instrumentor in (RequestsInstrumentor(), URLLib3Instrumentor()):
        if instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.uninstrument()
    if app_name_before is None:
        os.environ.pop("OTEL_SERVICE_NAME", None)
    else:
        os.environ["OTEL_SERVICE_NAME"] = app_name_before


@pytest.fixture
def build_app_with(monkeypatch):
    """Builds the app again with the given environment variables set, for a test of what the app
    is built with (its routes, its middleware).

    The app is built when app.main is imported, from the cached settings, so the cache is cleared
    and the module loaded again. Afterwards both are done once more without the variables, so the
    other tests get the app they expect. The lifespan is not run: it reads the mounted secrets.
    """
    main = importlib.import_module("app.main")

    try:
        with monkeypatch.context() as patched:

            def build(**environment_variables: str):
                for name, value in environment_variables.items():
                    patched.setenv(name, value)

                get_settings.cache_clear()
                return importlib.reload(main).app

            yield build
    finally:
        get_settings.cache_clear()
        importlib.reload(main)
