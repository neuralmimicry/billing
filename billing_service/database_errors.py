"""Check the database address and give short, fixed reasons for database errors."""
from __future__ import annotations

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

SCHEME = "postgresql+psycopg"
# Part of the driver's text -> the reason we give. The first match counts.
_REASONS = (
    (("connection refused",), "connection refused"),
    (("timeout expired", "timed out"), "no answer in time"),
    (("authentication failed", "no password supplied", "no pg_hba.conf entry"), "login refused"),
    (("failed to resolve host", "could not translate host name"), "host name not found"),
)
NO_CONNECTION = "no usable connection; check the address and the database server"


def database_address(value: str) -> URL:
    """Read BILLING_DATABASE_URL. An "@" in the host means that a part before it was not encoded."""
    if not value.startswith(f"{SCHEME}://"):
        raise ValueError(f"BILLING_DATABASE_URL must use {SCHEME}://")
    try:
        address = make_url(value)
    except (ArgumentError, ValueError):
        address = None
    if address is None or "@" in (address.host or ""):
        raise ValueError(
            f"BILLING_DATABASE_URL must be {SCHEME}://USER:PASSWORD@HOST/DATABASE, "
            "with special characters percent-encoded"
        )
    return address


def database_error_reason(error: BaseException) -> str:
    """Say in a few fixed words why the database could not be used."""
    error = getattr(error, "orig", None) or error
    sqlstate = getattr(error, "sqlstate", None)
    if sqlstate:  # an answer of the server, for example "CannotConnectNow (57P03)"
        return f"{type(error).__name__} ({sqlstate})"
    if not type(error).__module__.startswith("psycopg"):
        return type(error).__name__
    text = str(error).lower()
    for parts, reason in _REASONS:
        if any(part in text for part in parts):
            return reason
    return NO_CONNECTION
