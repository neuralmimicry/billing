import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from sqlalchemy import create_engine, select

import billing_service.app as billing
from billing_service.commerce import metadata
from billing_service.subscriptions import effective_status, subscription_events, subscriptions

PLANS = [
    {
        "id": "aarnn-explorer",
        "service": "aarnn",
        "name": "Explorer",
        "amount_minor": 2900,
        "currency": "GBP",
        "interval": "month",
        "limits": {"max_networks": 1, "max_neurons_per_network": 2000, "max_running_networks": 1, "max_devices": 1},
        "description": "One hosted brain for a single robot.",
        "features": ["1 brain", "1 device"],
    },
    {
        "id": "aarnn-builder",
        "service": "aarnn",
        "name": "Builder",
        "amount_minor": 14900,
        "limits": {"max_networks": 3, "max_neurons_per_network": 20000, "max_running_networks": 2, "max_devices": 5},
    },
]


@pytest.fixture
def subs(monkeypatch, tmp_path):
    monkeypatch.delenv("BILLING_DATABASE_URL", raising=False)
    monkeypatch.delenv("BILLING_CARDSTREAM_MERCHANT_ID", raising=False)
    monkeypatch.delenv("BILLING_CARDSTREAM_SIGNATURE_KEY", raising=False)
    monkeypatch.setenv("BILLING_APP_TOKENS", "aarnn-hosted=test-aarnn-token")
    monkeypatch.setenv("BILLING_PLANS_JSON", json.dumps(PLANS))
    monkeypatch.setenv("BILLING_SUBSCRIPTION_PROVIDER", "sandbox")
    monkeypatch.setenv("BILLING_SANDBOX_MODE", "1")
    monkeypatch.setenv("BILLING_POLICY_VERSION", "subs-v1")
    monkeypatch.setenv("BILLING_TERMS_URL", "https://neuralmimicry.ai/purchase-terms")
    engine = create_engine(f"sqlite:///{tmp_path / 'subs.db'}")
    metadata.create_all(engine)
    app = billing.create_app()
    app.config["TESTING"] = True
    app.extensions["commerce_engine"] = engine

    def identity():
        user = billing.request.headers.get("X-Test-User", "alice")
        if user == "anonymous":
            return None
        level = "control" if user == "operator" else "use"
        return {"authenticated": True, "user": user, "service_access": {"billing": {"access_level": level}}}

    monkeypatch.setattr(billing, "_identity_from_request", identity)
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("Unexpected network call"))
    return app.test_client(), engine


def subscribe(client, plan_id="aarnn-explorer", key=None, user="alice", **extra):
    payload = {"plan_id": plan_id, "idempotency_key": key or uuid.uuid4().hex, "accept_terms": True, "policy_version": "subs-v1"}
    payload.update(extra)
    return client.post("/api/billing/subscriptions", json=payload, headers={"X-Test-User": user})


def entitlement(client, user="alice", token="test-aarnn-token"):
    return client.get(f"/api/internal/entitlements/{user}?service=aarnn", headers={"Authorization": f"Bearer {token}"})


def test_plans_are_public_and_report_sandbox(subs):
    client, _ = subs
    response = client.get("/api/billing/plans?service=aarnn", headers={"X-Test-User": "anonymous"})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["sandbox"] is True
    assert [plan["id"] for plan in payload["plans"]] == ["aarnn-explorer", "aarnn-builder"]
    assert payload["plans"][1]["currency"] == "GBP"
    assert payload["plans"][1]["limits"]["max_devices"] == 5
    assert response.headers["Cache-Control"] == "no-store"


def test_sandbox_needs_double_opt_in_and_no_live_credentials(subs, monkeypatch):
    client, _ = subs
    monkeypatch.setenv("BILLING_SANDBOX_MODE", "0")
    assert client.get("/api/billing/plans").get_json()["available"] is False
    assert subscribe(client).status_code == 503
    monkeypatch.setenv("BILLING_SANDBOX_MODE", "1")
    monkeypatch.setenv("BILLING_CARDSTREAM_MERCHANT_ID", "live-merchant")
    assert client.get("/api/billing/plans").get_json()["available"] is False
    assert subscribe(client).get_json()["error"] == "subscriptions_unavailable"


def test_invalid_plan_catalogue_is_unavailable(subs, monkeypatch):
    client, _ = subs
    monkeypatch.setenv("BILLING_PLANS_JSON", json.dumps([{"id": "bad", "name": "Bad", "amount_minor": -1, "limits": {}}]))
    assert client.get("/api/billing/plans").get_json()["available"] is False


def test_sandbox_subscription_activates_without_charging(subs):
    client, engine = subs
    key = uuid.uuid4().hex
    response = subscribe(client, key=key)
    assert response.status_code == 201
    payload = response.get_json()
    subscription = payload["subscription"]
    assert subscription["status"] == "active"
    assert subscription["plan_id"] == "aarnn-explorer"
    assert subscription["limits"]["max_networks"] == 1
    assert payload["payment"] == {"provider": "sandbox", "status": "captured", "amount_charged_minor": 0}
    # A retried request returns the same subscription.
    again = subscribe(client, key=key)
    assert again.status_code == 200
    assert again.get_json()["subscription"]["id"] == subscription["id"]
    with engine.connect() as conn:
        events = [row.event_type for row in conn.execute(select(subscription_events.c.event_type)
                                                         .where(subscription_events.c.subscription_id == subscription["id"])
                                                         .order_by(subscription_events.c.created_at))]
    assert events == ["created", "activated"]


def test_one_live_subscription_per_service(subs):
    client, _ = subs
    assert subscribe(client).status_code == 201
    second = subscribe(client, plan_id="aarnn-builder")
    assert second.status_code == 409
    assert second.get_json()["error"] == "subscription_exists"
    # Another customer is unaffected.
    assert subscribe(client, user="bob").status_code == 201


def test_terms_and_plan_are_required(subs):
    client, _ = subs
    assert subscribe(client, accept_terms=False).get_json()["error"] == "terms_required"
    assert subscribe(client, policy_version="old").get_json()["error"] == "terms_required"
    assert subscribe(client, plan_id="unknown").get_json()["error"] == "invalid_plan"
    assert subscribe(client, key="short").get_json()["error"] == "invalid_request_id"
    assert subscribe(client, user="anonymous").status_code == 401


def test_entitlement_requires_an_app_token_and_reflects_the_plan(subs):
    client, _ = subs
    assert entitlement(client, token="wrong").status_code == 403
    before = entitlement(client).get_json()
    assert before["active"] is False
    assert before["limits"]["max_networks"] == 0
    subscription = subscribe(client, plan_id="aarnn-builder").get_json()["subscription"]
    after = entitlement(client).get_json()
    assert after["active"] is True
    assert after["plan_id"] == "aarnn-builder"
    assert after["subscription_id"] == subscription["id"]
    assert after["limits"] == {"max_networks": 3, "max_neurons_per_network": 20000, "max_running_networks": 2, "max_devices": 5}
    assert entitlement(client, user="bob").get_json()["active"] is False


def test_cancel_now_ends_the_entitlement_and_allows_a_new_plan(subs):
    client, _ = subs
    subscription = subscribe(client).get_json()["subscription"]
    other = client.post(f"/api/billing/subscriptions/{subscription['id']}/cancel", json={}, headers={"X-Test-User": "bob"})
    assert other.status_code == 404
    cancelled = client.post(f"/api/billing/subscriptions/{subscription['id']}/cancel", json={})
    assert cancelled.status_code == 200
    assert cancelled.get_json()["subscription"]["status"] == "cancelled"
    assert entitlement(client).get_json()["active"] is False
    assert subscribe(client, plan_id="aarnn-builder").status_code == 201
    listed = client.get("/api/billing/subscriptions").get_json()["subscriptions"]
    assert [item["status"] for item in listed] == ["active", "cancelled"]


def test_cancel_at_period_end_keeps_access_until_the_period_ends(subs):
    client, _ = subs
    subscription = subscribe(client).get_json()["subscription"]
    scheduled = client.post(f"/api/billing/subscriptions/{subscription['id']}/cancel", json={"at_period_end": True})
    assert scheduled.get_json()["subscription"]["cancel_at_period_end"] is True
    assert entitlement(client).get_json()["active"] is True


def test_effective_status_after_period_end():
    end = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    row = {"status": "active", "current_period_end": end, "cancel_at_period_end": 0, "provider": "cardstream"}
    assert effective_status(row) == "past_due"
    assert effective_status({**row, "provider": "sandbox"}) == "active"
    assert effective_status({**row, "cancel_at_period_end": 1}) == "cancelled"
    assert effective_status({**row, "status": "cancelled"}) == "cancelled"


def test_admin_list_requires_billing_control(subs):
    client, _ = subs
    subscribe(client)
    assert client.get("/api/billing/admin/subscriptions").status_code == 403
    listed = client.get("/api/billing/admin/subscriptions", headers={"X-Test-User": "operator"}).get_json()
    assert listed["subscriptions"][0]["user_id"] == "alice"


def test_live_subscription_index_rejects_a_racing_duplicate(subs):
    _, engine = subs
    row = dict(user_id="carol", service_key="aarnn", plan_id="aarnn-explorer", plan_name="Explorer", amount_minor=2900,
               currency="GBP", interval="month", limits_json="{}", status="active", provider="sandbox",
               policy_version="subs-v1", terms_url="https://neuralmimicry.ai/purchase-terms", cancel_at_period_end=0,
               created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00")
    with engine.begin() as conn:
        conn.execute(subscriptions.insert().values(id=str(uuid.uuid4()), idempotency_key=uuid.uuid4().hex, **row))
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(subscriptions.insert().values(id=str(uuid.uuid4()), idempotency_key=uuid.uuid4().hex, **row))
