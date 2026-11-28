"""Plan subscriptions and the entitlements hosted services enforce.

Billing is the record of what a customer subscribed to: the plan, its price,
the limits that came with it and every change of state. Hosted services (the
hosted AARNN control API first) never decide a customer's limits themselves;
they ask ``GET /api/internal/entitlements/<user>?service=<key>``.

Payment for a subscription goes through a provider. The only provider built
so far is ``sandbox``: it activates a subscription without moving money, for
staging and the integration environment. It must be switched on twice
(``BILLING_SUBSCRIPTION_PROVIDER=sandbox`` and ``BILLING_SANDBOX_MODE=1``) and
refuses to run where live Cardstream credentials are configured, so it cannot
give away a production plan. Recurring card payment is an open decision; until
it is made a production deployment reports subscriptions as unavailable.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import uuid
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import Column, Index, Integer, String, Table, Text, UniqueConstraint, insert, select, text, update
from sqlalchemy.exc import IntegrityError

from .commerce import CommerceError, _engine, _https_url, body, customer_route, metadata, now

LIVE_STATUSES = ("pending_payment", "active")
PLAN_LIMIT_FIELDS = ("max_networks", "max_neurons_per_network", "max_running_networks", "max_devices")
MAX_LIMIT = 10_000_000

subscriptions = Table(
    "billing_subscriptions", metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(128), nullable=False, index=True),
    Column("idempotency_key", String(80), nullable=False),
    Column("service_key", String(64), nullable=False),
    Column("plan_id", String(80), nullable=False),
    Column("plan_name", String(120), nullable=False),
    Column("amount_minor", Integer, nullable=False),
    Column("currency", String(3), nullable=False),
    Column("interval", String(16), nullable=False),
    Column("limits_json", Text, nullable=False),
    Column("status", String(32), nullable=False),
    Column("provider", String(32), nullable=False),
    Column("payment_reference", String(128), unique=True),
    Column("policy_version", String(80), nullable=False),
    Column("terms_url", Text, nullable=False),
    Column("current_period_start", String(40)),
    Column("current_period_end", String(40)),
    Column("cancel_at_period_end", Integer, nullable=False, default=0),
    Column("cancelled_at", String(40)),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    UniqueConstraint("user_id", "idempotency_key"),
)
# One live subscription per customer and service, even across racing workers.
Index(
    "uq_billing_subscriptions_live",
    subscriptions.c.user_id,
    subscriptions.c.service_key,
    unique=True,
    postgresql_where=text("status IN ('pending_payment', 'active')"),
    sqlite_where=text("status IN ('pending_payment', 'active')"),
)
subscription_events = Table(
    "billing_subscription_events", metadata,
    Column("id", String(36), primary_key=True),
    Column("subscription_id", String(36), nullable=False, index=True),
    Column("user_id", String(128), nullable=False, index=True),
    Column("event_type", String(40), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("detail_json", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

bp = Blueprint("subscriptions", __name__)


def _plans():
    """Validated plan catalogue from ``BILLING_PLANS_JSON`` (configuration, not code)."""
    try:
        plans = json.loads(os.getenv("BILLING_PLANS_JSON", "[]") or "[]")
    except ValueError:
        return None
    if not isinstance(plans, list):
        return None
    seen = set()
    validated = []
    for plan in plans:
        if not isinstance(plan, dict) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", str(plan.get("id", ""))):
            return None
        if plan["id"] in seen:
            return None
        seen.add(plan["id"])
        service = plan.get("service", "aarnn")
        if not isinstance(service, str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", service):
            return None
        if not isinstance(plan.get("name"), str) or not 1 <= len(plan["name"]) <= 120:
            return None
        if type(plan.get("amount_minor")) is not int or not 0 <= plan["amount_minor"] <= 100_000_000:
            return None
        if plan.get("currency", "GBP") != "GBP":
            return None
        if plan.get("interval", "month") not in ("month", "year"):
            return None
        limits = plan.get("limits")
        if not isinstance(limits, dict):
            return None
        clean_limits = {}
        for field in PLAN_LIMIT_FIELDS:
            value = limits.get(field, 0)
            if type(value) is not int or not 0 <= value <= MAX_LIMIT:
                return None
            clean_limits[field] = value
        description = plan.get("description", "")
        if not isinstance(description, str) or len(description) > 500:
            return None
        features = plan.get("features", [])
        if not isinstance(features, list) or not all(isinstance(item, str) and len(item) <= 160 for item in features):
            return None
        validated.append(dict(id=plan["id"], service=service, name=plan["name"], amount_minor=plan["amount_minor"],
                              currency="GBP", interval=plan.get("interval", "month"), limits=clean_limits,
                              description=description, features=features[:12]))
    return validated


def _provider():
    """The configured subscription payment provider, or ``None`` when unavailable."""
    provider = os.getenv("BILLING_SUBSCRIPTION_PROVIDER", "").strip().lower()
    if provider == "sandbox":
        if os.getenv("BILLING_SANDBOX_MODE", "").strip() != "1":
            return None
        # A sandbox must never sit beside live payment credentials.
        if os.getenv("BILLING_CARDSTREAM_MERCHANT_ID", "").strip() or os.getenv("BILLING_CARDSTREAM_SIGNATURE_KEY", "").strip():
            return None
        return "sandbox"
    return None


def _terms():
    version = (os.getenv("BILLING_SUBSCRIPTION_POLICY_VERSION") or os.getenv("BILLING_POLICY_VERSION") or "").strip()
    raw_terms = (os.getenv("BILLING_SUBSCRIPTION_TERMS_URL") or os.getenv("BILLING_TERMS_URL") or "").strip()
    try:
        terms = _https_url(raw_terms)
    except ValueError:
        terms = None
    if not version or len(version) > 80:
        version = None
    return terms, version


def _add_interval(start: datetime, interval: str) -> datetime:
    months = 12 if interval == "year" else 1
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return start.replace(year=year, month=month, day=day)


def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def effective_status(row, at: datetime | None = None) -> str:
    """The status a subscription has now, accounting for its period end.

    A sandbox subscription renews itself (nothing is charged). Any other active
    subscription whose period ended without a recorded renewal is ``past_due``;
    one set to cancel at period end is ``cancelled`` once the period is over.
    """
    status = row["status"]
    if status != "active":
        return status
    at = at or datetime.now(timezone.utc)
    end = _parse_time(row.get("current_period_end"))
    if end is None or at < end:
        return "active"
    if row.get("cancel_at_period_end"):
        return "cancelled"
    if row.get("provider") == "sandbox":
        return "active"
    return "past_due"


def public_subscription(row):
    return {
        "id": row["id"],
        "service": row["service_key"],
        "plan_id": row["plan_id"],
        "plan_name": row["plan_name"],
        "amount_minor": row["amount_minor"],
        "currency": row["currency"],
        "interval": row["interval"],
        "limits": json.loads(row["limits_json"]),
        "status": effective_status(row),
        "recorded_status": row["status"],
        "provider": row["provider"],
        "current_period_start": row["current_period_start"],
        "current_period_end": row["current_period_end"],
        "cancel_at_period_end": bool(row["cancel_at_period_end"]),
        "cancelled_at": row["cancelled_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _record_event(conn, row, event_type, actor, detail=None):
    conn.execute(insert(subscription_events).values(
        id=str(uuid.uuid4()), subscription_id=row["id"], user_id=row["user_id"], event_type=event_type,
        actor=actor, detail_json=json.dumps(detail or {}, sort_keys=True), created_at=now()))


def entitlement_for(user_id: str, service: str):
    """The live entitlement for one customer and service (fails closed)."""
    with _engine().connect() as conn:
        rows = conn.execute(select(subscriptions).where(
            subscriptions.c.user_id == user_id,
            subscriptions.c.service_key == service,
            subscriptions.c.status.in_(LIVE_STATUSES),
        )).mappings().all()
    for row in rows:
        if effective_status(row) == "active":
            return {
                "active": True,
                "user_id": user_id,
                "service": service,
                "plan_id": row["plan_id"],
                "subscription_id": row["id"],
                "status": "active",
                "current_period_end": row["current_period_end"],
                "limits": json.loads(row["limits_json"]),
            }
    return {
        "active": False,
        "user_id": user_id,
        "service": service,
        "plan_id": None,
        "subscription_id": None,
        "status": "none",
        "current_period_end": None,
        "limits": {field: 0 for field in PLAN_LIMIT_FIELDS},
    }


@bp.get("/api/billing/plans")
def list_plans():
    plans = _plans()
    provider = _provider()
    terms, version = _terms()
    available = bool(plans) and provider is not None and terms is not None and version is not None
    service = (request.args.get("service") or "").strip().lower()
    shown = [plan for plan in (plans or []) if not service or plan["service"] == service]
    return jsonify(available=available, provider=provider, sandbox=provider == "sandbox",
                   plans=shown, terms_url=terms, policy_version=version)


@bp.get("/api/billing/subscriptions")
@customer_route()
def list_subscriptions(identity):
    with _engine().connect() as conn:
        rows = conn.execute(select(subscriptions).where(subscriptions.c.user_id == identity["user"])
                            .order_by(subscriptions.c.created_at.desc()).limit(50)).mappings().all()
    return jsonify(subscriptions=[public_subscription(row) for row in rows])


@bp.get("/api/billing/subscriptions/<subscription_id>")
@customer_route()
def get_subscription(identity, subscription_id):
    with _engine().connect() as conn:
        row = conn.execute(select(subscriptions).where(subscriptions.c.id == subscription_id,
                                                       subscriptions.c.user_id == identity["user"])).mappings().first()
    if row is None:
        raise CommerceError("subscription_not_found", "Subscription not found.", 404)
    return jsonify(subscription=public_subscription(row))


@bp.post("/api/billing/subscriptions")
@customer_route()
def create_subscription(identity):
    plans = _plans()
    provider = _provider()
    terms, version = _terms()
    if not plans or provider is None or terms is None or version is None:
        raise CommerceError("subscriptions_unavailable", "Subscriptions are not available yet.", 503)
    payload = body()
    key = payload.get("idempotency_key", "")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
        raise CommerceError("invalid_request_id", "A subscription request ID is required.")
    if payload.get("accept_terms") is not True or payload.get("policy_version") != version:
        raise CommerceError("terms_required", "Please review and accept the current subscription terms.", 409)
    plan = next((item for item in plans if item["id"] == payload.get("plan_id")), None)
    if plan is None:
        raise CommerceError("invalid_plan", "Choose an available plan.")
    user = identity["user"]

    def existing(conn):
        return conn.execute(select(subscriptions).where(subscriptions.c.user_id == user,
                                                        subscriptions.c.idempotency_key == key)).mappings().first()

    created = False
    try:
        with _engine().begin() as conn:
            row = existing(conn)
            if row is None:
                live = conn.execute(select(subscriptions.c.id).where(
                    subscriptions.c.user_id == user,
                    subscriptions.c.service_key == plan["service"],
                    subscriptions.c.status.in_(LIVE_STATUSES))).first()
                if live is not None:
                    raise CommerceError("subscription_exists",
                                        "You already have a subscription for this service. Cancel it before choosing another plan.", 409)
                started = datetime.now(timezone.utc)
                subscription_id = str(uuid.uuid4())
                row = dict(id=subscription_id, user_id=user, idempotency_key=key, service_key=plan["service"],
                           plan_id=plan["id"], plan_name=plan["name"], amount_minor=plan["amount_minor"],
                           currency=plan["currency"], interval=plan["interval"],
                           limits_json=json.dumps(plan["limits"], sort_keys=True), status="pending_payment",
                           provider=provider, payment_reference=None, policy_version=version, terms_url=terms,
                           current_period_start=None, current_period_end=None, cancel_at_period_end=0,
                           cancelled_at=None, created_at=now(), updated_at=now())
                conn.execute(insert(subscriptions).values(**row))
                _record_event(conn, row, "created", user, {"plan_id": plan["id"], "provider": provider})
                if provider == "sandbox":
                    # Nothing is charged: the sandbox records a zero-value capture.
                    period_end = _add_interval(started, plan["interval"])
                    activation = dict(status="active", payment_reference=f"sandbox:{subscription_id}",
                                      current_period_start=started.isoformat(),
                                      current_period_end=period_end.isoformat(), updated_at=now())
                    conn.execute(update(subscriptions).where(subscriptions.c.id == subscription_id).values(**activation))
                    row.update(activation)
                    _record_event(conn, row, "activated", "sandbox",
                                  {"payment_reference": activation["payment_reference"], "amount_minor": 0})
                created = True
    except IntegrityError:
        with _engine().connect() as conn:
            row = existing(conn)
        if row is None:
            raise CommerceError("subscription_exists",
                                "You already have a subscription for this service. Cancel it before choosing another plan.", 409)
    if row["plan_id"] != plan["id"] or row["policy_version"] != version:
        raise CommerceError("subscription_conflict", "Start a new subscription request for this selection.", 409)
    return jsonify(subscription=public_subscription(row),
                   payment={"provider": row["provider"], "status": "captured" if row["status"] == "active" else row["status"],
                            "amount_charged_minor": 0 if row["provider"] == "sandbox" else row["amount_minor"]}), (201 if created else 200)


@bp.post("/api/billing/subscriptions/<subscription_id>/cancel")
@customer_route()
def cancel_subscription(identity, subscription_id):
    payload = body()
    at_period_end = payload.get("at_period_end") is True
    with _engine().begin() as conn:
        row = conn.execute(select(subscriptions).where(subscriptions.c.id == subscription_id,
                                                       subscriptions.c.user_id == identity["user"])
                           .with_for_update()).mappings().first()
        if row is None:
            raise CommerceError("subscription_not_found", "Subscription not found.", 404)
        row = dict(row)
        if row["status"] not in LIVE_STATUSES:
            return jsonify(subscription=public_subscription(row))
        if at_period_end and row["status"] == "active":
            changes = dict(cancel_at_period_end=1, updated_at=now())
            event = "cancel_scheduled"
        else:
            changes = dict(status="cancelled", cancelled_at=now(), updated_at=now())
            event = "cancelled"
        conn.execute(update(subscriptions).where(subscriptions.c.id == subscription_id).values(**changes))
        row.update(changes)
        _record_event(conn, row, event, identity["user"], {"at_period_end": at_period_end})
    return jsonify(subscription=public_subscription(row))


@bp.get("/api/billing/admin/subscriptions")
@customer_route(admin=True)
def admin_subscriptions(identity):
    status = (request.args.get("status") or "").strip()
    query = select(subscriptions).order_by(subscriptions.c.created_at.desc()).limit(200)
    if status:
        query = query.where(subscriptions.c.status == status)
    with _engine().connect() as conn:
        rows = conn.execute(query).mappings().all()
    return jsonify(subscriptions=[{**public_subscription(row), "user_id": row["user_id"]} for row in rows])


def register_subscriptions(app):
    from .app import require_app_token

    app.register_blueprint(bp)

    @app.get("/api/internal/entitlements/<user_id>")
    @require_app_token
    def internal_entitlement(user_id):
        user = str(user_id or "").strip()
        service = (request.args.get("service") or "aarnn").strip().lower()
        if not user or len(user) > 128 or not re.fullmatch(r"[a-z0-9_-]{1,64}", service):
            return jsonify(error="invalid_request"), 400
        return jsonify(entitlement_for(user, service))
