"""Special characters in the database password, and the reasons given for database errors."""
import contextlib
import socket
from urllib.parse import quote

import psycopg
import pytest
from sqlalchemy.exc import OperationalError

from billing_service.app import create_app

PASSWORDS = ["plain", "two words", "it's", "back\\slash", "50%", "a@b", "a/b", "a:b", "#1?&="]
WANTED_FORM = ("BILLING_DATABASE_URL must be postgresql+psycopg://USER:PASSWORD@HOST/DATABASE, "
               "with special characters percent-encoded")


def address(password, host="db.example.test", port=5432):
    return f"postgresql+psycopg://billing:{password}@{host}:{port}/commerce?connect_timeout=2"


@pytest.fixture
def app_with(monkeypatch):
    for name, value in {"AUTH_OPEN": "1", "DEV_MODE": "1", "REQUIRE_CUSTOMERS": "0"}.items():
        monkeypatch.setenv(f"BILLING_{name}", value)

    def make(database_url):
        monkeypatch.setenv("BILLING_DATABASE_URL", database_url)
        return create_app()

    return make


@contextlib.contextmanager
def closed_port():
    """A port that refuses connections: bound, but nobody listens on it."""
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        yield holder.getsockname()[1]


@pytest.mark.parametrize("password", PASSWORDS)
def test_password_with_special_characters(app_with, password):
    url = app_with(address(quote(password, safe=""))).extensions["commerce_engine"].url
    assert (url.username, url.password, url.host, url.port, url.database) == (
        "billing", password, "db.example.test", 5432, "commerce")


@pytest.mark.parametrize("password", ["a@b", "a@b:c"])
def test_address_that_is_not_encoded(app_with, password):
    with pytest.raises(ValueError) as error:
        app_with(address(password))
    assert str(error.value) == WANTED_FORM


def test_address_of_another_kind(app_with):
    with pytest.raises(ValueError) as error:
        app_with("sqlite:///commerce.db")
    assert str(error.value) == "BILLING_DATABASE_URL must use postgresql+psycopg://"


def prepare(app):
    result = app.test_cli_runner().invoke(args=["init-commerce-db"])
    return result.exit_code, result.output.strip()


def failed(reason):
    return 1, f"Error: The commerce schema could not be prepared: {reason}"


def test_schema_command_gives_the_reason_for_a_refused_connection(app_with):
    with closed_port() as port:
        assert prepare(app_with(address("plain", "127.0.0.1", port))) == failed("connection refused")


def test_schema_command_gives_the_reason_for_an_unknown_host(app_with):
    assert prepare(app_with(address("plain", "db.invalid"))) == failed("host name not found")


@pytest.mark.parametrize("error, reason", [
    (psycopg.OperationalError("connection failed: server: Connection refused"), "connection refused"),
    (psycopg.errors.ConnectionTimeout("connection timeout expired"), "no answer in time"),
    (psycopg.OperationalError('connection failed: FATAL:  password authentication failed for user "a"'), "login refused"),
    (psycopg.OperationalError("failed to resolve host 'db.example.test': unknown"), "host name not found"),
    (psycopg.OperationalError("a long text of the driver"),
     "no usable connection; check the address and the database server"),
    (psycopg.errors.CannotConnectNow("the database system is starting up"), "CannotConnectNow (57P03)"),
    (RuntimeError("anything else"), "RuntimeError"),
])
def test_reasons(error, reason):
    from billing_service.database_errors import database_error_reason

    assert database_error_reason(error) == reason
    assert database_error_reason(OperationalError("SELECT 1", {}, error)) == reason
