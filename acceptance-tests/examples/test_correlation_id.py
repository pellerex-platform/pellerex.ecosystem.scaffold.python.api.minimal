"""A caller's correlation id, which ties every log line of its request together. Release only: it
guards the path a deployed caller's request takes, through the platform's gateway to the app and
back, so a support engineer can find a call in the logs by the id its caller holds. On a local copy
there is no gateway, and the sample route's test already covers the app."""

import pytest
from pellerex_testing.acceptance import make_client, name_record

CORRELATION_ID_HEADER = "X-Correlation-Id"


@pytest.mark.release
def test_a_callers_correlation_id_comes_back_on_the_reply():
    # The id is named like a record the run creates, so the app's logs show the run's id.
    correlation_id = name_record("cid")
    print(f"Calling the sample route as {correlation_id}")
    reply = make_client().get("v1/hello", headers={CORRELATION_ID_HEADER: correlation_id})

    assert reply.status == 200
    assert reply.headers.get_all(CORRELATION_ID_HEADER) == [correlation_id]
