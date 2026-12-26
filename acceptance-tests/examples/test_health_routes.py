"""The health routes the platform asks to know the app has started, is alive and is ready.
Acceptance only: the platform's probes reach a deployed app directly, while a request through the
platform's gateway to a health route gets the gateway's own answer. So these routes can be tested
only where the tests reach the app directly, on a local copy."""

import pytest
from pellerex_testing.acceptance import make_client

HEALTH_ROUTES = ("health/startup", "health/live", "health/ready")


@pytest.mark.acceptance
def test_the_app_answers_healthy_on_its_three_health_routes():
    api = make_client()

    for route in HEALTH_ROUTES:
        print(f"Asking {route} whether the app is healthy")
        reply = api.get(route)

        assert reply.status == 200
        assert reply.text == "Healthy"
