"""The app's sample route. Release and Acceptance: one light request that creates nothing, so it is
safe against the live app, and true wherever the app runs."""

import pytest
from pellerex_testing.acceptance import make_client

SAMPLE_SCORE = 110


@pytest.mark.release
@pytest.mark.acceptance
def test_the_sample_route_answers_with_its_score():
    print("Asking the sample route for its score")
    reply = make_client().get("v1/hello")

    assert reply.status == 200
    assert reply.json()["score"] == SAMPLE_SCORE
