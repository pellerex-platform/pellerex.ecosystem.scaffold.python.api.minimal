"""The name each request's records carry to the node collector (RequestOperation): its method and
its route as the code declares it, never the address as it was called. And the limits each value of
a record is cut to on its way there."""

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.node_collector_records import cut_attributes, cut_text
from app.request_operation import get_request_operation, name_each_request


@pytest.fixture
def names_of_calls():
    """Makes a call to a small app and gives the name its records would carry. The app holds a
    route of each kind; its middleware reads the name, as the app's own request line does."""
    names: list[str] = []
    api = FastAPI()

    @api.middleware("http")
    async def keep_the_name(request, call_next):
        names.append(get_request_operation())
        return await call_next(request)

    orders = APIRouter(prefix="/orders")

    @orders.get("/{order_id}/lines/{line_id:int}")
    def read_line(order_id: str, line_id: int):
        return {}

    api.include_router(orders, prefix="/v1")

    @api.get("/v1/files/{path:path}")
    def read_file(path: str):
        return {}

    other_app = FastAPI()

    @other_app.get("/inside/{id}")
    def inside(id: str):
        return {}

    api.mount("/other", other_app)
    name_each_request(api)
    client = TestClient(api)

    def call(method: str, path: str) -> str:
        client.request(method, path)
        return names[-1]

    return call


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("GET", "/v1/orders/42/lines/7?customer=42", "GET /v1/orders/{order_id}/lines/{line_id}"),
        ("GET", "/v1/files/reports/june.txt", "GET /v1/files/{path}"),
        ("GET", "/other/inside/42", "GET /other/{path}"),
        # The address is known, but not with this method: the app answers 405.
        ("DELETE", "/v1/orders/42/lines/7", "DELETE /v1/orders/{order_id}/lines/{line_id}"),
        # No route: the method alone, never the address.
        ("GET", "/v1/orders/42", "GET"),
        ("GET", "/", "GET"),
        # A method the caller made up.
        ("MADEUP", "/v1/files/a", "_OTHER /v1/files/{path}"),
    ],
)
def test_a_call_is_named_by_its_method_and_route_and_never_by_its_address(
    names_of_calls, method, path, name
):
    assert names_of_calls(method, path) == name


def test_outside_a_request_there_is_no_name(names_of_calls):
    names_of_calls("GET", "/v1/files/a")

    assert get_request_operation() == ""


def test_on_azure_no_request_is_given_a_name(
    monkeypatch, telemetry_set_up_undone_afterwards, build_app_with
):
    monkeypatch.setattr(
        "azure.monitor.opentelemetry.configure_azure_monitor", lambda **options: None
    )
    app = build_app_with(
        AZURE_APP_INSIGHTS_CONNECTION_STRING=(
            "InstrumentationKey=00000000-0000-0000-0000-000000000000"
        )
    )
    names: list[str] = []

    @app.get("/v1/name")
    def keep_the_name():
        names.append(get_request_operation())

    TestClient(app).get("/v1/name")

    assert names == [""]


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("a" * 20, "a" * 20),
        ("a" * 21, "a" * 15 + "[cut]"),
        # Three bytes a character: seven do not fit, and five and the mark take all twenty.
        ("€" * 6, "€" * 6),
        ("€" * 7, "€" * 5 + "[cut]"),
        # Four bytes a character: the fourth would be cut in two, so it is left out whole.
        ("😀" * 6, "😀" * 3 + "[cut]"),
        # Half of a character pair becomes the replacement character, and two halves their whole.
        ("a\ud800b", "a\ufffdb"),
        ("\ud83d\ude00", "😀"),
    ],
)
def test_a_text_is_cut_at_its_limit_in_bytes_and_never_inside_a_character(text, sent):
    assert cut_text(text, 20) == sent
    assert len(sent.encode("utf-8")) <= 20


def test_a_stack_has_the_limit_of_a_text_and_every_other_value_a_lower_one():
    long = "a" * 40_000

    cut = cut_attributes({"exception.stacktrace": long, "exception.message": long, "Order": long})

    assert {name: len(value) for name, value in cut.items()} == {
        "exception.stacktrace": 32_768,
        "exception.message": 4_096,
        "Order": 4_096,
    }
    assert all(value.endswith("[cut]") for value in cut.values())


def test_a_value_that_is_no_text_goes_as_it_is_when_it_is_small_and_as_text_otherwise():
    assert cut_attributes(
        {"Count": 7, "Took": 1.5, "Paid": True, "None": None, "Large": 2**64, "List": ["a", 1]}
    ) == {
        "Count": 7,
        "Took": 1.5,
        "Paid": True,
        "None": None,
        "Large": "18446744073709551616",
        "List": "['a', 1]",
    }
    assert len(cut_attributes({"List": ["a" * 100] * 100})["List"]) == 4_096
