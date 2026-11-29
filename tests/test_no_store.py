"""Every reply carries Cache-Control: no-store, so no browser and no cache on the way keeps a copy
of a reply: the health routes, the sample routes and the error replies (404, 405, 422 and 500)."""

import pytest
from fastapi.testclient import TestClient

# Written out on purpose: a change to the header's value must fail a test.
NO_STORE = ["no-store"]


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/v1/hello", None, 200),
        ("POST", "/v1/echo", {"name": "Acme"}, 200),
        ("GET", "/no-such-route", None, 404),
        ("DELETE", "/v1/hello", None, 405),
        ("POST", "/v1/echo", {}, 422),
    ],
)
def test_reply_carries_no_store_when_a_route_answers(client, method, path, body, status):
    response = client.request(method, path, json=body)

    assert response.status_code == status
    assert response.headers.get_list("cache-control") == NO_STORE


@pytest.mark.parametrize("path", ["/health/startup", "/health/live", "/health/ready"])
def test_reply_carries_no_store_when_a_health_route_answers(client, path):
    # Healthy or Unhealthy, whichever the first health test has reached by now: both carry it.
    response = client.get(path)

    assert response.headers.get_list("cache-control") == NO_STORE


def test_reply_carries_no_store_when_the_app_fails_with_an_unexpected_error(monkeypatch):
    from app.main import app

    def fail():
        raise RuntimeError("the sample route failed")

    monkeypatch.setattr("app.routers.hello.get_settings", fail)

    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get("/v1/hello")

    assert response.status_code == 500
    assert response.json()["error"] == "internal_server_error"
    assert response.headers.get_list("cache-control") == NO_STORE
