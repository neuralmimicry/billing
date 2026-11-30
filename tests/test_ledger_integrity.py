"""Regression tests for ledger request ids, internal trust and transfers.

- IDPAY-G01: a browser caller must not be able to pre-claim the ledger id
  of another operation (a job debit, a refund clawback, a sale), and a reused
  id must never be reported as success for a different operation.
- IDPAY-G03: a service account is an internal actor only with Customers'
  explicit ``internal_service`` claim, not because of its name.
- IDPAY-G04: a transfer that debits the sender always credits the recipient.

Each scenario runs against both ledger behaviours where it matters: current
nmchain, which rejects conflicting ids with 409, and older releases, which
silently answered them as duplicates.
"""

from __future__ import annotations

import pytest

from billing_service.nmchain_client import NmChainError
from test_app import CURRENT_FEATURES, LEGACY_FEATURES, FakeChain, FakeCustomersClient, _build_app

REFINER = {"Authorization": "Bearer test-refiner-token"}
ALICE = {"X-Debug-User": "alice", "X-Debug-Role": "user"}
PASSWORD = "correct horse battery staple"

LEDGERS = [
    pytest.param(dict(features=CURRENT_FEATURES, conflict_mode="reject"), id="current-nmchain"),
    pytest.param(dict(features=LEGACY_FEATURES, conflict_mode="swallow"), id="legacy-nmchain"),
]


def _app(monkeypatch, ledger=None, **kwargs):
    chain = FakeChain(**(ledger or {}))
    customers = FakeCustomersClient(
        users={"alice": {"role": "user"}, "bob": {"role": "user"}},
        passwords={"alice": PASSWORD},
    )
    app = _build_app(monkeypatch, customers_client=kwargs.pop("customers_client", customers), chain=chain, **kwargs)
    return app, app.test_client(), chain


def _ledger(chain, account):
    return chain.ledger_entries("user", account, limit=100)["entries"]


def _job_debit(client, request_id, tokens, account="alice"):
    return client.post(
        f"/api/internal/accounts/user/{account}/events",
        headers=REFINER,
        json={"entry_type": "debit", "delta": -tokens, "request_id": request_id, "meta": {"job_id": "job-1"}},
    )


# --- IDPAY-G01 -----------------------------------------------------------


@pytest.mark.parametrize("ledger", LEDGERS)
def test_browser_debit_cannot_preclaim_a_job_debit_id(monkeypatch, ledger):
    _, client, chain = _app(monkeypatch, ledger)

    attack = client.post(
        "/api/tokens",
        headers=ALICE,
        json={"action": "debit", "token_amount": 1, "request_id": "job-debit:job-1:user"},
    )
    assert attack.status_code == 200
    assert attack.get_json()["entry"]["request_id"].startswith("browser:alice:debit:")

    job = _job_debit(client, "job-debit:job-1:user", 50)
    assert job.status_code == 200
    payload = job.get_json()
    assert payload.get("duplicate") is not True
    assert payload["entry"]["delta"] == -50, "the real job debit must not collapse into the 1-token debit"
    by_id = {entry["request_id"]: entry["delta"] for entry in _ledger(chain, "alice")}
    assert by_id["job-debit:job-1:user"] == -50
    assert by_id[attack.get_json()["entry"]["request_id"]] == -1


@pytest.mark.parametrize("ledger", LEDGERS)
def test_browser_transfer_id_cannot_preclaim_a_refund_clawback(monkeypatch, ledger):
    _, client, chain = _app(monkeypatch, ledger)
    response = client.post(
        "/api/tokens",
        headers=ALICE,
        json={
            "action": "transfer",
            "recipient": "bob",
            "password": PASSWORD,
            "token_amount": 5,
            "transfer_id": "cardstream-refund-debit:refund-1",
        },
    )
    assert response.status_code == 200
    assert response.get_json()["transfer"]["id"] == "transfer:alice:cardstream-refund-debit:refund-1"
    ids = {entry["request_id"] for entry in _ledger(chain, "alice")}
    assert "cardstream-refund-debit:refund-1" not in ids


def test_browser_debit_retry_is_idempotent_but_reuse_for_another_amount_is_refused(monkeypatch):
    _, client, _ = _app(monkeypatch)
    first = client.post("/api/tokens", headers=ALICE, json={"action": "debit", "token_amount": 3, "request_id": "op-1"})
    assert first.status_code == 200
    balance = first.get_json()["balance"]

    retry = client.post("/api/tokens", headers=ALICE, json={"action": "debit", "token_amount": 3, "request_id": "op-1"})
    assert retry.status_code == 200
    assert retry.get_json()["balance"] == balance
    assert retry.get_json()["entry"]["request_id"] == first.get_json()["entry"]["request_id"]

    reuse = client.post("/api/tokens", headers=ALICE, json={"action": "debit", "token_amount": 30, "request_id": "op-1"})
    assert reuse.status_code == 409
    assert reuse.get_json()["error"] == "request_id_conflict"


def test_browser_request_ids_are_length_limited(monkeypatch):
    _, client, _ = _app(monkeypatch)
    response = client.post(
        "/api/tokens",
        headers=ALICE,
        json={"action": "debit", "token_amount": 1, "request_id": "x" * 129},
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_request_id"


@pytest.mark.parametrize(
    "request_id",
    ["browser:alice:debit:1", "transfer:alice:1", "billing-grant:alice:1", "cardstream-refund-debit:r1", "cardstream-sale:o1"],
)
def test_internal_callers_cannot_use_billing_owned_id_namespaces(monkeypatch, request_id):
    _, client, _ = _app(monkeypatch)
    event = client.post(
        "/api/internal/accounts/user/alice/events",
        headers=REFINER,
        json={"entry_type": "debit", "delta": -1, "request_id": request_id},
    )
    assert event.status_code == 400
    assert event.get_json()["error"] == "reserved_request_id"
    payment = client.post(
        "/api/internal/payments",
        headers=REFINER,
        json={"user_id": "alice", "tokens": 1, "request_id": request_id},
    )
    assert payment.status_code == 400


def test_legacy_ledger_duplicate_for_another_operation_is_not_reported_as_success(monkeypatch):
    """Older nmchain answered a reused id with duplicate: true and another
    operation's entry (or none). Billing must not pass that on as success."""
    _, client, _ = _app(monkeypatch, dict(features=LEGACY_FEATURES, conflict_mode="swallow"))
    assert _job_debit(client, "job-debit:job-9:user", 5).status_code == 200

    other_account = _job_debit(client, "job-debit:job-9:user", 5, account="bob")
    assert other_account.status_code == 409
    assert other_account.get_json()["error"] == "request_id_conflict"

    other_type = client.post(
        "/api/internal/accounts/user/alice/events",
        headers=REFINER,
        json={"entry_type": "grant", "delta": 5, "request_id": "job-debit:job-9:user"},
    )
    assert other_type.status_code == 409


def test_current_ledger_conflict_is_passed_on_as_409(monkeypatch):
    _, client, _ = _app(monkeypatch)
    assert _job_debit(client, "job-debit:job-7:user", 5).status_code == 200
    assert _job_debit(client, "job-debit:job-7:user", 5).get_json()["duplicate"] is True
    conflict = _job_debit(client, "job-debit:job-7:user", 1)
    assert conflict.status_code == 409
    assert conflict.get_json()["error"] == "request_id_conflict"


# --- IDPAY-G03 -----------------------------------------------------------


def _service_session(**claims):
    return {
        "authenticated": True,
        "identity_type": "service_account",
        "service_account_id": "refiner",
        "service_key": "refiner",
        "user": "refiner",
        "role": "service_account",
        "groups": ["ops"],
        **claims,
    }


def test_service_account_named_for_an_internal_service_is_not_trusted_without_the_claim(monkeypatch):
    customers = FakeCustomersClient(
        sessions={
            "svc-impostor": _service_session(service_account_id="evil-bot", user="evil-bot", internal_service=False),
            "svc-internal": _service_session(internal_service=True),
            "svc-pre-upgrade": _service_session(),
        }
    )
    _, client, _ = _app(monkeypatch, auth_open=False, customers_client=customers)

    impostor = client.post(
        "/api/internal/accounts/user/alice/events",
        headers={"Authorization": "Bearer svc-impostor"},
        json={"entry_type": "grant", "delta": 1_000_000, "request_id": "mint-1"},
    )
    assert impostor.status_code == 403
    assert client.get("/api/internal/accounts/user/alice", headers={"Authorization": "Bearer svc-impostor"}).status_code == 403

    trusted = client.get("/api/internal/accounts/user/alice", headers={"Authorization": "Bearer svc-internal"})
    assert trusted.status_code == 200
    # A Customers release that does not send the claim yet keeps working.
    legacy = client.get("/api/internal/accounts/user/alice", headers={"Authorization": "Bearer svc-pre-upgrade"})
    assert legacy.status_code == 200


# --- IDPAY-G04 -----------------------------------------------------------


@pytest.mark.parametrize("ledger", LEDGERS)
def test_transfer_credits_the_recipient_on_a_deduplicating_ledger(monkeypatch, ledger):
    _, client, chain = _app(monkeypatch, ledger)
    bob_before = chain.account_snapshot("user", "bob")["balance"]
    alice_before = chain.account_snapshot("user", "alice")["balance"]

    response = client.post(
        "/api/tokens",
        headers=ALICE,
        json={"action": "transfer", "recipient": "bob", "password": PASSWORD, "token_amount": 15, "transfer_id": "t-1"},
    )

    assert response.status_code == 200, response.get_json()
    assert chain.account_snapshot("user", "alice")["balance"] == alice_before - 15
    assert chain.account_snapshot("user", "bob")["balance"] == bob_before + 15
    assert response.get_json()["recipient"]["entry"]["delta"] == 15
    atomic = "atomic_transfer_v1" in ledger["features"]
    assert response.get_json()["transfer"]["atomic"] is atomic
    assert bool(chain.transfer_calls) is atomic

    retry = client.post(
        "/api/tokens",
        headers=ALICE,
        json={"action": "transfer", "recipient": "bob", "password": PASSWORD, "token_amount": 15, "transfer_id": "t-1"},
    )
    assert retry.status_code == 200
    assert chain.account_snapshot("user", "bob")["balance"] == bob_before + 15, "a retried transfer must not pay twice"


def test_atomic_transfer_shortfall_is_refused_without_moving_tokens(monkeypatch):
    _, client, chain = _app(monkeypatch)
    # The pre-check sees the cached snapshot; the ledger then refuses because
    # a concurrent spend left too little available.
    chain._snapshots[("user", "alice")]["reserved"] = 120
    response = client.post(
        "/api/tokens",
        headers=ALICE,
        json={"action": "transfer", "recipient": "bob", "password": PASSWORD, "token_amount": 10},
    )
    assert response.status_code == 409
    assert response.get_json()["error"] == "insufficient_tokens"
    assert chain.account_snapshot("user", "bob")["balance"] == 40


def test_legacy_transfer_rolls_back_when_the_credit_is_refused(monkeypatch):
    _, client, chain = _app(monkeypatch, dict(features=LEGACY_FEATURES, conflict_mode="swallow"))
    alice_before = chain.account_snapshot("user", "alice")["balance"]
    original = chain.apply_token

    def refuse_credit(scope, account_id, **values):
        if account_id == "bob" and values["entry_type"] == "transfer_in":
            raise NmChainError("ledger refused the entry", status=400)
        return original(scope, account_id, **values)

    chain.apply_token = refuse_credit
    response = client.post(
        "/api/tokens",
        headers=ALICE,
        json={"action": "transfer", "recipient": "bob", "password": PASSWORD, "token_amount": 10},
    )
    assert response.status_code == 503
    assert response.get_json()["error"] == "transfer_credit_failed"
    assert chain.account_snapshot("user", "alice")["balance"] == alice_before
    assert chain.account_snapshot("user", "bob")["balance"] == 40
