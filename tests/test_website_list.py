"""The websites whose browser pages may call the app (CORS) come from the settings, and there are
none by default: with none listed the app sends no origin headers, and with one listed only that
website gets them, never with the browser's cookies."""

import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings

LISTED_WEBSITE = "https://www.example.com"
ANOTHER_WEBSITE = "https://www.example.org"


def send_preflight(test_client: TestClient, website: str):
    """Sends the check a browser makes before a page on that website posts JSON to the app."""
    return test_client.options(
        "/v1/echo",
        headers={
            "Origin": website,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )


@pytest.fixture
def app_with_one_website(build_app_with):
    """The app as it is built when the settings list one website. The calls these tests make do
    not need its lifespan."""
    return TestClient(build_app_with(CORS_ALLOWED_ORIGINS=json.dumps([LISTED_WEBSITE])))


@pytest.mark.parametrize("environment", ["qualityassurance", "staging", "production"])
def test_website_list_is_empty_when_the_app_runs_in_qualityassurance_staging_or_production(
    monkeypatch, environment
):
    monkeypatch.setenv("ENVIRONMENT", environment)

    assert Settings().cors_allowed_origins == []


def test_reply_has_no_origin_header_when_no_website_is_listed(client):
    assert get_settings().cors_allowed_origins == []

    response = client.get("/v1/hello", headers={"Origin": LISTED_WEBSITE})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_preflight_gets_no_origin_header_when_no_website_is_listed(client):
    assert get_settings().cors_allowed_origins == []

    response = send_preflight(client, LISTED_WEBSITE)

    assert "access-control-allow-origin" not in response.headers


def test_reply_has_the_origin_header_when_the_website_is_listed(app_with_one_website):
    response = app_with_one_website.get("/v1/hello", headers={"Origin": LISTED_WEBSITE})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == LISTED_WEBSITE
    assert "access-control-allow-credentials" not in response.headers


def test_reply_has_no_origin_header_when_a_website_that_is_not_listed_calls(
    app_with_one_website,
):
    response = app_with_one_website.get("/v1/hello", headers={"Origin": ANOTHER_WEBSITE})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_preflight_is_answered_when_the_listed_website_asks(app_with_one_website):
    response = send_preflight(app_with_one_website, LISTED_WEBSITE)

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == LISTED_WEBSITE
    assert "POST" in response.headers["access-control-allow-methods"]
    assert response.headers["access-control-allow-headers"] == "content-type"
    assert "access-control-allow-credentials" not in response.headers
    # Starlette answers a preflight itself, before the app: the reply still carries no-store.
    assert response.headers.get_list("cache-control") == ["no-store"]


def test_preflight_is_refused_when_a_website_that_is_not_listed_asks(app_with_one_website):
    response = send_preflight(app_with_one_website, ANOTHER_WEBSITE)

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
