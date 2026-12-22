"""Database check tests (plan step 1420): /health/database answers reached, not-reached or none,
never anything more, and the health routes answer as before while the database is down.

Most tests sign in to a stand-in for the SQL Server driver. One test signs in with the real driver,
to a local port nobody listens on, to prove the driver takes the settings the check reads from the
connection string Pellerex writes.
"""

import asyncio
import logging
import threading
import time

import mssql_python
import pytest

from app import database_check
from app.config import Secrets, get_secrets
from app.database_check import DatabaseCheckUnreadableConnectionString, read_driver_settings

# The form EngineeringOps writes into the app's vault (its DatabaseConnectionStringPattern), with
# a made-up server, database, user and password. The password holds "=", as one EngineeringOps
# makes can.
PELLEREX_CONNECTION_STRING = (
    "Server=tcp:tezt-sql.database.windows.net,1433;Initial Catalog=tezt-orders;"
    "Persist Security Info=False;User ID=tezt-orders-user;Password=tezt-Pa55=w0rd-value;"
    "MultipleActiveResultSets=True;Encrypt=True;TrustServerCertificate=False;"
    "Connection Timeout=30;"
)
PASSWORD = "tezt-Pa55=w0rd-value"

NOT_REACHED_REPLY = '{"database":"not-reached"}'


class StandInConnection:
    """What the stand-in driver hands back on a sign-in: it records the read's time limit and each
    statement, and answers every read with one row."""

    def __init__(self, database: "StandInDatabase") -> None:
        self._database = database

    @property
    def timeout(self) -> int:
        return self._database.read_time_limit

    @timeout.setter
    def timeout(self, seconds: int) -> None:
        self._database.read_time_limit = seconds

    def cursor(self) -> "StandInConnection":
        return self

    def execute(self, statement: str) -> None:
        self._database.statements.append(statement)

    def fetchone(self) -> tuple[int]:
        return (1,)

    def close(self) -> None:
        self._database.closed_connections += 1


class StandInDatabase:
    """Stands in for the SQL Server driver's connect: it records each sign-in, then fails as told,
    or waits until released, or hands back a connection."""

    def __init__(
        self,
        sign_in_failure: Exception | None = None,
        released: threading.Event | None = None,
    ) -> None:
        self.sign_ins: list[dict] = []
        self.statements: list[str] = []
        self.read_time_limit: int | None = None
        self.closed_connections = 0
        self._sign_in_failure = sign_in_failure
        self._released = released

    def connect(self, **settings) -> StandInConnection:
        self.sign_ins.append(settings)
        if self._released is not None:
            self._released.wait(timeout=10)
        if self._sign_in_failure is not None:
            raise self._sign_in_failure
        return StandInConnection(self)


def refused_sign_in() -> mssql_python.OperationalError:
    """The driver's error for a refused sign-in, made as the driver makes it: its numbers, and the
    server's words, which name the user and the server."""
    return mssql_python.OperationalError(
        "Invalid authorization specification",
        "[Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Login failed for user "
        "'tezt-orders-user'. Cannot open server 'tezt-sql' requested by the login.",
        sqlstate="28000",
        native_error=18456,
    )


@pytest.fixture
def stand_in_database(monkeypatch):
    """Puts a stand-in in place of the driver's connect, made with the given behaviour."""

    def make(**behaviour) -> StandInDatabase:
        database = StandInDatabase(**behaviour)
        monkeypatch.setattr(mssql_python, "connect", database.connect)
        return database

    return make


@pytest.fixture
def give_the_app(client):
    """Gives the app a connection string, as the file mounted from its vault would."""

    def give(connection_string: str | None) -> None:
        client.app.dependency_overrides[get_secrets] = lambda: Secrets(
            DbConnectionString=connection_string
        )

    yield give
    client.app.dependency_overrides.pop(get_secrets, None)


@pytest.fixture
def database_check_lines(caplog):
    """The lines the database check writes."""
    caplog.set_level(logging.INFO, logger="app.database_check")
    return lambda: [record for record in caplog.records if record.name == "app.database_check"]


def test_the_database_check_answers_reached_when_the_database_answers_the_read(
    client, give_the_app, stand_in_database, database_check_lines
):
    stand_in_database()
    give_the_app(PELLEREX_CONNECTION_STRING)

    reply = client.get("/health/database")

    assert (reply.status_code, reply.headers["content-type"], reply.json()) == (
        200,
        "application/json",
        {"database": "reached"},
    )
    assert database_check_lines() == []


def test_the_database_check_sends_only_select_1_and_leaves_no_transaction_open(
    client, give_the_app, stand_in_database
):
    database = stand_in_database()
    give_the_app(PELLEREX_CONNECTION_STRING)

    client.get("/health/database")

    assert database.statements == ["SELECT 1"]
    assert database.sign_ins[0]["autocommit"] is True
    assert database.closed_connections == 1


def test_the_database_check_signs_in_with_each_setting_the_connection_string_names(
    client, give_the_app, stand_in_database
):
    database = stand_in_database()
    give_the_app(PELLEREX_CONNECTION_STRING)

    client.get("/health/database")

    assert [
        {name: value for name, value in sign_in.items() if name not in ("timeout", "autocommit")}
        for sign_in in database.sign_ins
    ] == [
        {
            "server": "tcp:tezt-sql.database.windows.net,1433",
            "database": "tezt-orders",
            "uid": "tezt-orders-user",
            "pwd": PASSWORD,
            "encrypt": "yes",
            "trustservercertificate": "no",
        }
    ]


def test_the_database_check_gives_the_sign_in_and_the_read_5_seconds(
    client, give_the_app, stand_in_database
):
    database = stand_in_database()
    give_the_app(PELLEREX_CONNECTION_STRING)

    client.get("/health/database")

    assert database_check.DATABASE_CHECK_TIME_LIMIT_SECONDS == 5
    assert (database.sign_ins[0]["timeout"], database.read_time_limit) == (5, 5)


@pytest.mark.parametrize("connection_string", [None, ""], ids=["no secret", "an empty secret"])
def test_the_database_check_answers_none_when_the_app_has_no_connection_string(
    client, give_the_app, stand_in_database, connection_string
):
    database = stand_in_database()
    give_the_app(connection_string)

    reply = client.get("/health/database")

    assert (reply.status_code, reply.json()) == (200, {"database": "none"})
    assert database.sign_ins == []


def test_the_database_check_answers_not_reached_when_the_database_refuses_the_sign_in(
    client, give_the_app, stand_in_database, database_check_lines
):
    stand_in_database(sign_in_failure=refused_sign_in())
    give_the_app(PELLEREX_CONNECTION_STRING)

    reply = client.get("/health/database")

    assert (reply.status_code, reply.json()) == (503, {"database": "not-reached"})
    # The driver's numbers only: the server's words name the user and the server.
    assert [(line.levelname, line.getMessage()) for line in database_check_lines()] == [
        (
            "WARNING",
            "Database check: the database was not reached (SQL error 18456, SQLSTATE 28000)",
        )
    ]


def test_the_database_check_answers_not_reached_when_the_database_does_not_answer_in_time(
    client, give_the_app, stand_in_database, database_check_lines, monkeypatch
):
    # The time limit is cut to 1 second so the test is quick; the test above pins it at 5.
    monkeypatch.setattr(database_check, "DATABASE_CHECK_TIME_LIMIT_SECONDS", 1)
    released = threading.Event()
    stand_in_database(released=released)
    give_the_app(PELLEREX_CONNECTION_STRING)

    start = time.monotonic()
    try:
        reply = client.get("/health/database")
    finally:
        released.set()

    assert (reply.status_code, reply.json()) == (503, {"database": "not-reached"})
    assert time.monotonic() - start < 3
    assert [line.getMessage() for line in database_check_lines()] == [
        "Database check: the database did not answer within 1 seconds"
    ]


@pytest.mark.parametrize(
    ("connection_string", "sign_in_failure"),
    [
        (PELLEREX_CONNECTION_STRING, refused_sign_in()),
        (PELLEREX_CONNECTION_STRING, ConnectionError(f"could not sign in with {PASSWORD}")),
        ("Server=tezt-sql;a part with no equals sign", None),
        ("Server=tezt-sql;Data Source=tezt-other-sql;Initial Catalog=tezt-orders", None),
    ],
    ids=[
        "a refused sign-in",
        "an error that repeats the password",
        "a string that cannot be read",
        "a setting the check does not read",
    ],
)
def test_the_answer_holds_no_connection_string_server_name_or_error_text_whatever_fails(
    client, give_the_app, stand_in_database, connection_string, sign_in_failure
):
    stand_in_database(sign_in_failure=sign_in_failure)
    give_the_app(connection_string)

    reply = client.get("/health/database")

    assert (reply.status_code, reply.text) == (503, NOT_REACHED_REPLY)


@pytest.mark.parametrize(
    ("sign_in_failure", "reason"),
    [
        (
            mssql_python.OperationalError(
                "Client unable to establish connection",
                "[Microsoft][ODBC Driver 18 for SQL Server]TCP Provider: tezt-sql unreachable",
                sqlstate="08001",
            ),
            "SQLSTATE 08001",
        ),
        (
            mssql_python.OperationalError(
                "Client unable to establish connection", "[Microsoft][SQL Server]tezt-sql said no"
            ),
            "OperationalError",
        ),
        (ConnectionError(f"could not sign in to tezt-sql with {PASSWORD}"), "ConnectionError"),
    ],
    ids=[
        "a driver error with no SQL error number",
        "a driver error with no numbers",
        "any other error",
    ],
)
def test_the_log_line_names_any_failure_without_its_text(
    client, give_the_app, stand_in_database, database_check_lines, sign_in_failure, reason
):
    stand_in_database(sign_in_failure=sign_in_failure)
    give_the_app(PELLEREX_CONNECTION_STRING)

    client.get("/health/database")

    assert [line.getMessage() for line in database_check_lines()] == [
        f"Database check: the database was not reached ({reason})"
    ]


def test_the_log_line_names_a_setting_the_check_does_not_read_but_never_its_value(
    client, give_the_app, stand_in_database, database_check_lines
):
    database = stand_in_database()
    give_the_app("Server=tezt-sql;Data Source=tezt-other-sql;Initial Catalog=tezt-orders")

    client.get("/health/database")

    assert database.sign_ins == []
    assert [line.getMessage() for line in database_check_lines()] == [
        "Database check: the database was not reached (the connection string holds a setting "
        "the check does not read: 'data source')"
    ]


@pytest.mark.parametrize(
    ("setting_left_out", "word"),
    [
        ("Server=tcp:tezt-sql.database.windows.net,1433;", "server"),
        ("Initial Catalog=tezt-orders;", "database"),
        ("User ID=tezt-orders-user;", "user"),
        (f"Password={PASSWORD};", "password"),
    ],
    ids=["no server", "no database", "no user", "no password"],
)
def test_the_database_check_answers_not_reached_without_a_sign_in_when_a_needed_setting_is_missing(
    client, give_the_app, stand_in_database, database_check_lines, setting_left_out, word
):
    database = stand_in_database()
    give_the_app(PELLEREX_CONNECTION_STRING.replace(setting_left_out, ""))

    reply = client.get("/health/database")

    assert (reply.status_code, reply.text) == (503, NOT_REACHED_REPLY)
    assert database.sign_ins == []
    assert [line.getMessage() for line in database_check_lines()] == [
        f"Database check: the database was not reached (the connection string names no {word})"
    ]


def test_startup_live_and_ready_answer_as_before_while_the_database_is_not_reached(
    client, give_the_app, stand_in_database
):
    database = stand_in_database(sign_in_failure=refused_sign_in())
    give_the_app(PELLEREX_CONNECTION_STRING)
    tester = client.app.state.health_tester
    asyncio.run(tester.test())

    assert client.get("/health/database").status_code == 503
    assert {
        path: f"{reply.status_code} {reply.text}"
        for path in ("/health/startup", "/health/live", "/health/ready")
        for reply in [client.get(path)]
    } == {
        "/health/startup": "200 Healthy",
        "/health/live": "200 Healthy",
        "/health/ready": "200 Healthy",
    }
    # The health test signed in to nothing: the one sign-in is the database check's own.
    assert len(database.sign_ins) == 1


def test_a_call_to_the_database_check_writes_a_request_line(
    client, give_the_app, stand_in_database, caplog
):
    # Only Pellerex's move job calls it, rarely, so its line shows when a move checked.
    caplog.set_level(logging.INFO, logger="app.http")
    stand_in_database()
    give_the_app(PELLEREX_CONNECTION_STRING)

    client.get("/health/database")

    assert [
        (record.RequestPath, record.StatusCode)
        for record in caplog.records
        if record.name == "app.http"
    ] == [("/health/database", 200)]


def test_the_driver_takes_the_settings_read_from_the_connection_string_pellerex_writes():
    # The real driver refuses this form as it is ("Unknown keyword 'initial catalog'", and
    # Encrypt=True). Handed the settings the check reads from it, it signs in to a local port
    # nobody listens on and fails only there, on the network.
    settings = read_driver_settings(
        "Server=tcp:127.0.0.1,1;Initial Catalog=tezt-orders;Persist Security Info=False;"
        f"User ID=tezt-orders-user;Password={PASSWORD};MultipleActiveResultSets=True;"
        "Encrypt=True;TrustServerCertificate=False;Connection Timeout=30;"
    )

    with pytest.raises(mssql_python.OperationalError) as failure:
        mssql_python.connect(timeout=1, autocommit=True, **settings)

    assert failure.value.driver_error == "Client unable to establish connection"
    assert "Invalid value specified for connection string attribute" not in str(failure.value)
    assert PASSWORD not in str(failure.value)


def test_reading_the_templates_local_sample_takes_its_own_spellings():
    # The spellings of secrets.example, which start/setup-secrets.sh mounts for a local run.
    assert read_driver_settings(
        "Server=localhost;Database=tezt-orders;User Id=sa;Password=ChangeMe123!;"
        "TrustServerCertificate=True;"
    ) == {
        "server": "localhost",
        "database": "tezt-orders",
        "uid": "sa",
        "pwd": "ChangeMe123!",
        "trustservercertificate": "yes",
    }


def test_reading_takes_the_drivers_own_spellings_as_they_are():
    assert read_driver_settings(
        "SERVER=tezt-sql;DATABASE=tezt-orders;UID=tezt-orders-user;PWD=tezt-value;Encrypt=strict"
    ) == {
        "server": "tezt-sql",
        "database": "tezt-orders",
        "uid": "tezt-orders-user",
        "pwd": "tezt-value",
        "encrypt": "strict",
    }


def test_reading_refuses_a_part_with_no_equals_sign_without_repeating_it():
    with pytest.raises(DatabaseCheckUnreadableConnectionString) as refusal:
        read_driver_settings("Server=tezt-sql;tezt-secret-looking-part")

    assert str(refusal.value) == "a part of the connection string has no '='"
