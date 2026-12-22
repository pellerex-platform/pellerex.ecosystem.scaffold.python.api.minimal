"""The database check (plan step 1420, MC-D51): whether this copy of the app reaches the database
its connection string names.

Before Pellerex moves an app's compute to its other cloud, its move job asks the app's copy there
this one question. The check signs in to the database and sends one read, ``SELECT 1``, which saves
nothing, and gives both 5 seconds. It is not part of the health test (:mod:`app.health_tester`),
so a database that is down never takes the app's copies out of service or restarts them.

Its answer is one word, the same in every Pellerex API template: ``reached``, ``not-reached``, or
``none`` when the app has no connection string. Why a check failed goes in one log line of the
app's own, never in the answer. The line gives the driver's error numbers, never the database's
own words, which name the user, the server and the caller's address, and never the connection
string or its password.

The connection string is the one EngineeringOps writes into the app's vault, in the form .NET
reads: ``Server=tcp:<server>,1433;Initial Catalog=<database>;Persist Security Info=False;User
ID=<user>;Password=<password>;MultipleActiveResultSets=True;Encrypt=True;
TrustServerCertificate=False;Connection Timeout=30;``. Microsoft's Python driver, mssql-python,
refuses that form ("Unknown keyword 'initial catalog'") and refuses ``Encrypt=True``, so the check
reads the string itself and hands the driver each setting by the driver's own name.
"""

from __future__ import annotations

import asyncio
import logging
from enum import StrEnum

import mssql_python

# How long the check may take. The driver gets the same limit for its sign-in and for the read,
# so the thread that waits on it ends by itself after the check has answered.
DATABASE_CHECK_TIME_LIMIT_SECONDS = 5

# The connection string's settings the check reads, in lower case, each with the driver's own
# name. Both spellings are read: the .NET one EngineeringOps writes, with the template's local
# sample (secrets.example), and the driver's own.
DATABASE_CHECK_DRIVER_SETTING_NAMES = {
    "server": "server",
    "initial catalog": "database",
    "database": "database",
    "user id": "uid",
    "uid": "uid",
    "password": "pwd",
    "pwd": "pwd",
    "encrypt": "encrypt",
    "trustservercertificate": "trustservercertificate",
}

# Settings EngineeringOps writes that do not change whether the database answers one read on one
# connection: the check sets its own time limit, and keeps no session information.
DATABASE_CHECK_SETTINGS_LEFT_OUT = frozenset(
    {"persist security info", "multipleactiveresultsets", "connection timeout"}
)

# .NET's words for on and off, in the two settings that take them, become the driver's.
DATABASE_CHECK_DRIVER_SWITCH_WORDS = {"true": "yes", "false": "no"}
DATABASE_CHECK_SWITCH_SETTINGS = frozenset({"encrypt", "trustservercertificate"})

# The settings no sign-in goes without, by the driver's names, each with the word the log line
# uses for it. A string that names no one of them answers not-reached without a sign-in.
DATABASE_CHECK_REQUIRED_SETTINGS = {
    "server": "server",
    "database": "database",
    "uid": "user",
    "pwd": "password",
}

logger = logging.getLogger("app.database_check")


class DatabaseCheckUnreadableConnectionString(ValueError):
    """A connection string the check cannot sign in with. Its text names a setting, never a
    value, so the log line can carry it as it is."""


class DatabaseCheckAnswer(StrEnum):
    """The check's answer, word for word the same in every Pellerex API template."""

    REACHED = "reached"
    NOT_REACHED = "not-reached"
    NONE = "none"


async def check_database(connection_string: str | None) -> DatabaseCheckAnswer:
    """Signs in to the database the connection string names and sends ``SELECT 1``.

    ``none`` when there is no connection string, or an empty one. ``not-reached`` when the string
    cannot be read, the sign-in or the read fails, or both together take more than 5 seconds; the
    reason goes in one warning line. The driver waits on the network, so it runs in a thread of its
    own and the app's event loop keeps answering other calls.
    """
    if not connection_string:
        return DatabaseCheckAnswer.NONE

    time_limit = asyncio.timeout(DATABASE_CHECK_TIME_LIMIT_SECONDS)
    try:
        async with time_limit:
            driver_settings = read_driver_settings(connection_string)
            await asyncio.to_thread(_sign_in_and_read, driver_settings)
    except Exception as error:
        # What the database or the driver raises is the check's answer, not an error of the app.
        # Only the time limit running out means the database did not answer: the driver can raise
        # TimeoutError of its own sooner, such as for its sign-in, and keeps its own reason.
        if time_limit.expired():
            logger.warning(
                "Database check: the database did not answer within %d seconds",
                DATABASE_CHECK_TIME_LIMIT_SECONDS,
            )
        else:
            logger.warning(
                "Database check: the database was not reached (%s)",
                _describe_failure(error),
            )
        return DatabaseCheckAnswer.NOT_REACHED
    return DatabaseCheckAnswer.REACHED


def read_driver_settings(connection_string: str) -> dict[str, str]:
    """The connection string's settings, by the driver's own names.

    The string is split at each ``;`` and each part at its first ``=``: a password EngineeringOps
    makes can hold ``=`` but never ``;`` (CommonLayer's ``GenerateRandomPassword``). Names are read
    in any case. A value in quotes is not unquoted, as EngineeringOps writes none. A part the check
    cannot read, or a string that names no server, database, user or password, raises
    ``DatabaseCheckUnreadableConnectionString`` naming the setting, never its value: the driver
    ignores a setting it does not know when it is handed one by name, and the check never guesses.
    """
    driver_settings: dict[str, str] = {}
    for part in connection_string.split(";"):
        if not part.strip():
            continue
        name, equals_sign, value = part.partition("=")
        if not equals_sign:
            raise DatabaseCheckUnreadableConnectionString(
                "a part of the connection string has no '='"
            )
        name = name.strip().lower()
        if name in DATABASE_CHECK_SETTINGS_LEFT_OUT:
            continue
        driver_name = DATABASE_CHECK_DRIVER_SETTING_NAMES.get(name)
        if driver_name is None:
            raise DatabaseCheckUnreadableConnectionString(
                f"the connection string holds a setting the check does not read: {name!r}"
            )
        value = value.strip()
        if driver_name in DATABASE_CHECK_SWITCH_SETTINGS:
            value = DATABASE_CHECK_DRIVER_SWITCH_WORDS.get(value.lower(), value)
        driver_settings[driver_name] = value
    for driver_name, word in DATABASE_CHECK_REQUIRED_SETTINGS.items():
        if not driver_settings.get(driver_name):
            raise DatabaseCheckUnreadableConnectionString(f"the connection string names no {word}")
    return driver_settings


def _sign_in_and_read(driver_settings: dict[str, str]) -> None:
    """Signs in and sends ``SELECT 1``, with autocommit on, so the read leaves no transaction open.

    The driver keeps its default connection pool: it has no way to leave one connection out of
    it, only a switch for the whole app, which would also take the pool from the app's own
    database code.
    """
    connection = mssql_python.connect(
        timeout=DATABASE_CHECK_TIME_LIMIT_SECONDS, autocommit=True, **driver_settings
    )
    try:
        connection.timeout = DATABASE_CHECK_TIME_LIMIT_SECONDS
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        cursor.fetchone()
    finally:
        connection.close()


def _describe_failure(error: Exception) -> str:
    """Why the check failed, in words that name no user, server, database or address.

    A driver error gives its numbers only: SQL Server's own (18456 for a refused sign-in) and the
    ODBC state (28000), as its text names the user and the server. The check's own error names a
    setting, never its value, so it is given as it is. Any other error gives only its type.

    18456 can also mean the database is missing. SQL Server answers a sign-in to a database that
    does not exist with two errors, 4060 (it cannot open the database) and then 18456, but the
    driver hands the check only the second: mssql-python 1.20.0 raises 18456 with SQLSTATE 28000
    for a missing database and for a wrong password alike, with either of its two engines, and
    4060 is in neither the error's numbers nor its text. The line can name only what it is given.
    """
    if isinstance(error, DatabaseCheckUnreadableConnectionString):
        return str(error)
    if not isinstance(error, mssql_python.Error):
        return type(error).__name__
    numbers = []
    if error.native_error is not None:
        numbers.append(f"SQL error {error.native_error}")
    if error.sqlstate:
        numbers.append(f"SQLSTATE {error.sqlstate}")
    return ", ".join(numbers) or type(error).__name__
