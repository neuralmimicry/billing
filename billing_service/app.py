from __future__ import annotations

import hashlib
import logging
import os
import secrets
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlencode

from flask import Flask, Response, current_app, jsonify, make_response, redirect, render_template, request, send_from_directory, url_for

from .access import (
    SERVICE_ACCESS_CONTROL,
    SERVICE_ACCESS_USE,
    access_at_least,
    can_control_billing,
    can_use_billing,
    resolve_identity_service_access,
)
from .config import DEBUG_HEADERS, Settings
from .customers_client import CustomersClient, CustomersClientError
from .dashboard_analytics import build_admin_dashboard, build_customer_dashboard, extract_observed_accounts
from .infrastructure_budgets import BudgetError, create_budget, create_hold, disable_budget, get_hold, list_budget_events, list_budgets, reconcile_hold
from .nmchain_client import (
    FEATURE_ATOMIC_TRANSFER,
    LedgerConflictError,
    NmChainClient,
    NmChainError,
    verified_entry,
)

logger = logging.getLogger(__name__)

# Ledger request-id namespaces that Billing mints itself. Browser-supplied
# idempotency keys are always rewritten into ``browser:<user>:`` or
# ``transfer:<user>:``, and internal callers may not send ids in these
# namespaces, so no caller can pre-claim the id of another operation
# (IDPAY-G01).
BILLING_REQUEST_ID_PREFIXES = ("browser:", "transfer:", "billing-", "cardstream-")
MAX_CLIENT_REQUEST_ID_LENGTH = 128


def _settings() -> Settings:
    from flask import current_app

    return current_app.extensions["nm_settings"]


def _dev_auth_open() -> bool:
    """True only for explicit local development with open auth (G9).

    ``Settings.from_env`` already refuses ``BILLING_AUTH_OPEN`` without
    ``BILLING_DEV_MODE`` and in production. Checking both flags again here keeps
    the X-Debug-* paths closed even for a ``Settings`` built some other way.
    """
    settings = _settings()
    return bool(settings.auth_open and settings.dev_mode)


def _chain() -> Optional[NmChainClient]:
    from flask import current_app

    return current_app.extensions.get("nm_chain")


def _customers() -> Optional[CustomersClient]:
    from flask import current_app

    return current_app.extensions.get("customers_client")


def _budget_engine():
    return current_app.extensions.get("commerce_engine")


def _budget_failure(error: BudgetError) -> Response:
    return jsonify({"error": error.code}), error.status


def _budget_limit(value: Any, default: int, maximum: int) -> int:
    try:
        return max(1, min(int(value or default), maximum))
    except (TypeError, ValueError):
        return default


def _extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return auth_header.strip()


def _match_app_token() -> Optional[str]:
    token = _extract_bearer_token(request.headers.get("Authorization") or request.headers.get("authorization"))
    if not token:
        return None
    for app_id, value in _settings().app_tokens.items():
        if secrets.compare_digest(token, value):
            return app_id
    return None


def _trusted_internal_service_keys() -> set[str]:
    return {
        str(app_id or "").strip()
        for app_id in _settings().app_tokens.keys()
        if str(app_id or "").strip()
    }


def _match_service_account_actor() -> Optional[str]:
    """Return the internal actor for a Customers service-account token.

    A service account is an internal actor only when Customers marks it with
    the explicit ``internal_service: true`` claim (set only by admins or the
    operator bootstrap) **and** its ``service_key`` names one of Billing's
    app tokens. The name alone is not trust: a delegated group manager could
    create a service account called ``billing`` (IDPAY-G03).

    Customers releases that predate the claim do not send the field at all;
    only then does the name match still apply, so a rolling upgrade keeps
    existing internal callers working. Once Customers sends the field,
    anything but ``true`` is refused.
    """
    identity = _identity_from_request()
    if not isinstance(identity, dict):
        return None
    if str(identity.get("identity_type") or "").strip().lower() != "service_account":
        return None
    service_key = str(identity.get("service_key") or "").strip()
    if not service_key or service_key not in _trusted_internal_service_keys():
        return None
    if "internal_service" not in identity or identity.get("internal_service") is None:
        logger.warning(
            "Customers did not send internal_service for service account %s; "
            "trusting it by service_key until Customers is upgraded",
            identity.get("service_account_id") or identity.get("user"),
        )
        return service_key
    if identity.get("internal_service") is not True:
        return None
    return service_key


def require_app_token(view: Callable[..., Response]) -> Callable[..., Response]:
    def wrapper(*args: Any, **kwargs: Any) -> Response:
        actor = _match_app_token()
        if not actor:
            try:
                actor = _match_service_account_actor()
            except CustomersClientError as exc:
                logger.warning("internal service-token resolution failed: %s", exc)
                return jsonify({"error": "auth_unavailable"}), 503
        if not actor:
            return jsonify({"error": "forbidden"}), 403
        request.environ["nm.app_actor"] = actor
        return view(*args, **kwargs)

    wrapper.__name__ = view.__name__
    return wrapper


def _allowed_origin() -> Optional[str]:
    configured = os.getenv("BILLING_CORS_ORIGINS") or os.getenv("NEURALMIMICRY_SITE_BASE") or "https://neuralmimicry.ai"
    allowed = {item.strip().rstrip("/") for item in configured.split(",") if item.strip()}
    origin = (request.headers.get("Origin") or "").rstrip("/")
    return origin if origin and origin in allowed else None


def _apply_cors(response: Response) -> Response:
    allowed = _allowed_origin()
    if allowed:
        response.headers["Access-Control-Allow-Origin"] = allowed
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
        response.headers["Access-Control-Allow-Methods"] = "GET,POST,DELETE,OPTIONS"
    return response


def _require_chain() -> NmChainClient:
    chain = _chain()
    if not chain:
        raise NmChainError("nmchain_not_configured")
    return chain


def _identity_from_request() -> Optional[Dict[str, Any]]:
    if _dev_auth_open():
        user = (request.headers.get("X-Debug-User") or "developer").strip()
        role = (request.headers.get("X-Debug-Role") or "admin").strip() or "admin"
        groups = _coerce_identity_groups(request.headers.get("X-Debug-Groups"))
        active_team = _normalize_active_team(request.headers.get("X-Debug-Active-Team"))
        return _normalize_identity(
            {
                "authenticated": True,
                "user": user,
                "role": role,
                "groups": groups,
                "active_team": active_team,
            }
        )
    client = _customers()
    if not client:
        if _settings().require_customers:
            raise CustomersClientError("customers_not_configured")
        return None
    payload = client.resolve_session(
        authorization=request.headers.get("Authorization") or request.headers.get("authorization"),
        cookie_header=request.headers.get("Cookie"),
    )
    if payload.get("authenticated"):
        return _normalize_identity(payload)
    return None


def _verify_password(username: str, password: str) -> bool:
    client = _customers()
    if not client:
        return _dev_auth_open()
    payload = client.verify_credentials(username, password)
    return bool(payload.get("authenticated"))


def _client_request_id(payload: Dict[str, Any], *keys: str) -> Optional[str]:
    """The caller's idempotency key, or None. Raises ValueError if too long."""
    for key in keys:
        value = str(payload.get(key) or "").strip()
        if value:
            if len(value) > MAX_CLIENT_REQUEST_ID_LENGTH:
                raise ValueError("invalid_request_id")
            return value
    return None


def _browser_request_id(user: str, operation: str, client_value: Optional[str]) -> str:
    """Bind a browser idempotency key to its user and operation.

    Browser requests never reach nmchain with a caller-chosen id. A retry
    with the same key maps to the same id, so idempotency still holds, but
    the id can never equal a job, refund, sale or transfer id.
    """
    return f"browser:{user}:{operation}:{client_value or uuid.uuid4().hex}"


def _ledger_conflict_response() -> Response:
    return jsonify(
        {
            "error": "request_id_conflict",
            "details": "This request ID was already used for a different operation.",
        }
    ), 409


def _parse_token_amount(value: Any) -> int:
    try:
        if value in (None, ""):
            return 0
        return int(float(value))
    except Exception:
        return 0


def _resolve_known_user(username: str) -> Optional[Dict[str, Any]]:
    cleaned = str(username or "").strip()
    if not cleaned:
        return None
    client = _customers()
    if client:
        payload = client.get_user(cleaned)
        payload_user = str(payload.get("user") or "").strip()
        user_record = payload.get("user_record") if isinstance(payload.get("user_record"), dict) else {}
        record_user = str(user_record.get("username") or "").strip()
        if payload_user == cleaned or record_user == cleaned:
            return payload
        return None
    if _dev_auth_open():
        return {
            "authenticated": True,
            "user": cleaned,
            "role": "user",
            "groups": ["user"],
            "user_record": {"username": cleaned, "role": "user", "groups": ["user"]},
        }
    raise CustomersClientError("customers_not_configured")


def _coerce_identity_groups(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_values = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, (list, tuple, set)):
        raw_values = [str(item).strip() for item in value if str(item).strip()]
    else:
        raw_values = []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        lowered = item.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        normalized.append(lowered)
    return normalized


def _coerce_optional_int(value: Any, default: int = 0) -> int:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except Exception:
        return default


def _normalize_active_team(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, dict):
        payload = dict(value)
        team_id = str(payload.get("team_id") or payload.get("id") or "").strip()
        if not team_id:
            return None
        payload["team_id"] = team_id
        return payload
    if isinstance(value, str):
        team_id = value.strip()
        if team_id:
            return {"team_id": team_id}
    return None


def _normalize_identity(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    user = str(payload.get("user") or "").strip()
    if not user:
        return None
    identity_type = str(payload.get("identity_type") or "").strip().lower() or None
    default_role = "service_account" if identity_type == "service_account" else "user"
    role = str(payload.get("role") or default_role).strip().lower() or default_role
    groups = _coerce_identity_groups(payload.get("groups"))
    if role and role != "service_account" and role not in groups:
        groups.insert(0, role)
    active_team = _normalize_active_team(payload.get("active_team"))
    service_access = resolve_identity_service_access(
        {
            **payload,
            "identity_type": identity_type,
        },
        # The debug override exists for auth-open development only. Honouring it
        # behind Customers let any signed-in user claim billing:control.
        debug_value=request.headers.get("X-Debug-Service-Access") if _dev_auth_open() else None,
    )
    billing_access = str((service_access.get("billing") or {}).get("access_level") or "").strip().lower() or "none"
    return {
        **payload,
        "authenticated": bool(payload.get("authenticated")),
        "identity_type": identity_type,
        "user": user,
        "role": role,
        "groups": groups,
        "active_team": active_team,
        "team_count": _coerce_optional_int(payload.get("team_count"), 1 if active_team else 0),
        "pending_invitation_count": _coerce_optional_int(payload.get("pending_invitation_count"), 0),
        "is_admin": role == "admin" or "admin" in groups,
        "service_access": service_access,
        "billing_access": billing_access,
        "can_use_billing": access_at_least(billing_access, SERVICE_ACCESS_USE),
        "can_control_billing": access_at_least(billing_access, SERVICE_ACCESS_CONTROL),
    }


def _active_team_label(identity: Optional[Dict[str, Any]]) -> Optional[str]:
    active_team = identity.get("active_team") if isinstance(identity, dict) else None
    if not isinstance(active_team, dict):
        return None
    return (
        str(active_team.get("team_name") or "").strip()
        or str(active_team.get("name") or "").strip()
        or str(active_team.get("team_id") or "").strip()
        or None
    )


def _normalize_snapshot(snapshot: Dict[str, Any], *, include_btc_rate: bool = False) -> Dict[str, Any]:
    balance = int(snapshot.get("balance") or snapshot.get("tokens") or 0)
    paid_balance = int(snapshot.get("paid_balance") or balance)
    free_balance = int(snapshot.get("free_balance") or 0)
    reserved = int(snapshot.get("reserved") or 0)
    available = int(snapshot.get("available") or max(0, balance - reserved))
    in_use = int(snapshot.get("in_use") or reserved)
    capacity = int(snapshot.get("capacity") or snapshot.get("last_topup_tokens") or balance)
    display_capacity = int(snapshot.get("display_capacity") or max(1, capacity, balance))
    low_threshold = int(snapshot.get("low_threshold") or (round(capacity * 0.2) if capacity else 0))
    payload = {
        "balance": balance,
        "tokens": balance,
        "paid_balance": paid_balance,
        "free_balance": free_balance,
        "available": available,
        "reserved": reserved,
        "in_use": in_use,
        "last_topup_tokens": int(snapshot.get("last_topup_tokens") or capacity or 0),
        "capacity": capacity,
        "display_capacity": display_capacity,
        "low_threshold": low_threshold,
        "status": snapshot.get("status") or ("low" if capacity and balance <= low_threshold else "ok"),
        "last_topup_at": snapshot.get("last_topup_at"),
        "updated_at": snapshot.get("updated_at"),
        "spent_total": int(snapshot.get("spent_total") or 0),
        "cashout_total": int(snapshot.get("cashout_total") or 0),
        "shortfall_total": int(snapshot.get("shortfall_total") or 0),
        "free_grant_total": int(snapshot.get("free_grant_total") or 0),
        "identity": snapshot.get("identity") if isinstance(snapshot.get("identity"), dict) else None,
        "scope": snapshot.get("scope") or "personal",
    }
    if include_btc_rate:
        payload["btc_rate"] = _settings().btc_rate
    return payload


def _user_snapshot(user: str) -> Dict[str, Any]:
    chain = _require_chain()
    snapshot = chain.account_snapshot("user", user)
    return _normalize_snapshot(snapshot, include_btc_rate=True)


def _account_snapshot(scope: str, account_id: str) -> Dict[str, Any]:
    chain = _require_chain()
    snapshot = chain.account_snapshot(scope, account_id)
    return _normalize_snapshot(snapshot, include_btc_rate=(scope == "user"))


def _ledger_entries(scope: str, account_id: str, limit: int) -> Dict[str, Any]:
    chain = _require_chain()
    return chain.ledger_entries(scope, account_id, limit=limit)


def _request_path_with_query() -> str:
    path = request.full_path if request.query_string else request.path
    return path[:-1] if path.endswith("?") else path


def _login_redirect() -> Response:
    return redirect(f"/login?{urlencode({'next': _request_path_with_query()})}", code=302)


def _api_origin_hint() -> str:
    host = (request.headers.get("X-Forwarded-Host") or request.host or "").strip()
    return host or "billing.internal"


def _dashboard_bootstrap(kind: str, *, identity: Dict[str, Any]) -> Dict[str, Any]:
    groups = identity.get("groups") if isinstance(identity.get("groups"), list) else []
    return {
        "kind": kind,
        "identity": {
            "user": identity.get("user"),
            "identity_type": identity.get("identity_type"),
            "role": identity.get("role"),
            "groups": groups,
            "active_team": identity.get("active_team"),
            "team_count": identity.get("team_count"),
            "pending_invitation_count": identity.get("pending_invitation_count"),
            "billing_access": identity.get("billing_access"),
            "service_access": identity.get("service_access"),
        },
        "can_switch_dashboard": bool(identity.get("can_control_billing")),
        "endpoints": {
            "data": "/api/billing/dashboard/customer" if kind == "customer" else "/api/billing/dashboard/admin",
            "customer": "/billing",
            "admin": "/billing/admin",
        },
        "export_prefix": f"neuralmimicry-billing-{kind}",
    }


def _customer_dashboard_payload(user: str) -> Dict[str, Any]:
    settings = _settings()
    snapshot = _user_snapshot(user)
    ledger_payload = _ledger_entries("user", user, settings.dashboard_customer_ledger_limit)
    entries = ledger_payload.get("entries") if isinstance(ledger_payload.get("entries"), list) else []
    return build_customer_dashboard(
        snapshot,
        entries,
        btc_rate=settings.btc_rate,
        anomaly_config=settings.anomaly_config(),
    )


def _admin_dashboard_payload() -> Dict[str, Any]:
    settings = _settings()
    chain = _require_chain()
    chain_status = chain.chain_status()
    blocks_payload = chain.list_blocks(limit=settings.dashboard_admin_block_limit)
    blocks = blocks_payload.get("blocks") if isinstance(blocks_payload.get("blocks"), list) else []
    observed_accounts = extract_observed_accounts(blocks)
    snapshots_by_account: Dict[str, Dict[str, Any]] = {}
    for account in observed_accounts[: settings.dashboard_admin_account_limit]:
        scope = str(account.get("scope") or "user").strip() or "user"
        account_id = str(account.get("account_id") or "").strip()
        account_ref = str(account.get("account_ref") or f"{scope}/{account_id}").strip()
        if not account_id:
            continue
        try:
            snapshots_by_account[account_ref] = _normalize_snapshot(chain.account_snapshot(scope, account_id))
        except NmChainError as exc:
            logger.warning("admin snapshot failed for %s: %s", account_ref, exc)
    return build_admin_dashboard(
        chain_status,
        blocks,
        snapshots_by_account,
        btc_rate=settings.btc_rate,
        anomaly_config=settings.anomaly_config(),
    )


def _execute_transfer(
    chain: NmChainClient,
    user: str,
    target_user: str,
    tokens: int,
    transfer_id: str,
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    """Move ``tokens`` from ``user`` to ``target_user`` exactly once.

    When nmchain advertises ``atomic_transfer_v1`` both legs are sealed in
    one ledger transaction, so the recipient is always credited when the
    sender is debited (IDPAY-G04). Older nmchain releases get two legs with
    distinct ids (``<id>:out``, ``<id>:in``); the credit is verified, and the
    debit is reversed if the credit is missing.

    Returns the transfer outcome, or ``{"error": ..., "status": ...}`` for a
    refusal the caller should pass on. Raises :class:`NmChainError` for
    ledger outages and conflicts.
    """
    if FEATURE_ATOMIC_TRANSFER in chain.features():
        try:
            result = chain.transfer_tokens(
                from_scope="user",
                from_account_id=user,
                to_scope="user",
                to_account_id=target_user,
                tokens=tokens,
                request_id=transfer_id,
                meta=meta,
            )
        except NmChainError as exc:
            if exc.code == "insufficient_tokens":
                return {
                    "error": "insufficient_tokens",
                    "details": "Not enough available tokens to transfer.",
                    "requested": tokens,
                    "status": 409,
                }
            raise
        sender_entry = verified_entry(result, scope="user", account_id=user, entry_types={"transfer_out"})
        recipient_entry = verified_entry(
            {"entry": result.get("counterparty_entry"), "duplicate": result.get("duplicate")},
            scope="user",
            account_id=target_user,
            entry_types={"transfer_in"},
        )
        sent = abs(int(sender_entry.get("delta") or 0))
        received = int(recipient_entry.get("delta") or 0)
        if sent != tokens or received != tokens:
            raise LedgerConflictError("atomic transfer legs do not match the request")
        sender_meta = sender_entry.get("meta") if isinstance(sender_entry.get("meta"), dict) else {}
        return {
            "atomic": True,
            "tokens": tokens,
            "paid_tokens": int(sender_meta.get("paid_used") or 0),
            "free_tokens": int(sender_meta.get("free_used") or 0),
            "sender_entry": sender_entry,
            "recipient_entry": recipient_entry,
        }

    sender_result = chain.apply_token(
        "user",
        user,
        entry_type="transfer_out",
        delta=-tokens,
        request_id=f"{transfer_id}:out",
        meta=meta,
    )
    sender_entry = verified_entry(sender_result, scope="user", account_id=user, entry_types={"transfer_out"})
    sender_entry_meta = sender_entry.get("meta") if isinstance(sender_entry.get("meta"), dict) else {}
    shortfall = int(sender_entry.get("shortfall") or sender_entry_meta.get("shortfall") or 0)
    used_total = abs(int(sender_entry.get("delta") or 0))
    if shortfall > 0 or used_total < tokens:
        return {
            "error": "insufficient_tokens",
            "details": "Not enough available tokens to transfer.",
            "requested": tokens,
            "used": used_total,
            "shortfall": max(shortfall, tokens - used_total),
            "status": 409,
        }
    paid_tokens = int(sender_entry_meta.get("paid_used") or 0)
    free_tokens = int(sender_entry_meta.get("free_used") or 0)
    recipient_meta = {**meta, "tokens": used_total, "paid_tokens": paid_tokens, "free_tokens": free_tokens}
    failure: Optional[NmChainError] = None
    recipient_entry: Dict[str, Any] = {}
    # The credit has its own id, so repeating it after a lost response is
    # safe: nmchain replays the committed entry instead of crediting twice.
    # Only a refusal or a second failure leads to the rollback below.
    for _attempt in range(2):
        try:
            recipient_result = chain.apply_token(
                "user",
                target_user,
                entry_type="transfer_in",
                delta=used_total,
                request_id=f"{transfer_id}:in",
                meta=recipient_meta,
            )
            recipient_entry = verified_entry(recipient_result, scope="user", account_id=target_user, entry_types={"transfer_in"})
            if int(recipient_entry.get("delta") or 0) != used_total:
                raise LedgerConflictError("recipient credit does not match the debit")
            failure = None
            break
        except NmChainError as exc:
            failure = exc
            if exc.status is not None and exc.status < 500:
                break
    if failure is None:
        return {
            "atomic": False,
            "tokens": used_total,
            "paid_tokens": paid_tokens,
            "free_tokens": free_tokens,
            "sender_entry": sender_entry,
            "recipient_entry": recipient_entry,
        }

    logger.error("transfer credit failed for %s -> %s (%s), attempting rollback: %s", user, target_user, transfer_id, failure)
    rollback_meta = {
        "tokens": used_total,
        "source": "billing_transfer_rollback",
        "transfer_id": transfer_id,
        "from_user": target_user,
        "to_user": user,
        "note": "automatic rollback",
        "paid_tokens": paid_tokens,
        "free_tokens": free_tokens,
    }
    try:
        rollback = chain.apply_token(
            "user",
            user,
            entry_type="transfer_in",
            delta=used_total,
            request_id=f"{transfer_id}:rollback",
            meta=rollback_meta,
        )
        verified_entry(rollback, scope="user", account_id=user, entry_types={"transfer_in"})
    except NmChainError as rollback_exc:
        logger.error("transfer rollback failed for %s: %s", transfer_id, rollback_exc)
        return {
            "error": "transfer_credit_failed",
            "details": "Recipient credit failed and the sender balance could not be restored automatically.",
            "transfer_id": transfer_id,
            "status": 503,
        }
    return {
        "error": "transfer_credit_failed",
        "details": "Recipient credit failed and the sender balance was restored.",
        "transfer_id": transfer_id,
        "status": 503,
    }


def create_app() -> Flask:
    settings = Settings.from_env()
    if settings.auth_open:
        logger.warning(
            "billing is running in DEVELOPMENT mode with open auth: X-Debug-* headers "
            "set the caller's identity and service access. Never expose this process."
        )
    app = Flask(__name__)
    app.extensions["nm_settings"] = settings
    app.extensions["nm_chain"] = NmChainClient.from_env()
    app.extensions["customers_client"] = CustomersClient.from_env()
    from .commerce import register_commerce
    register_commerce(app)
    from .subscriptions import register_subscriptions
    register_subscriptions(app)

    @app.before_request
    def _before_request() -> Optional[Response]:
        if not settings.auth_open:
            # Outside development nothing reads these headers. Reject them so a
            # caller that bypasses the edge proxy guard learns nothing and every
            # attempt is logged (G9).
            present = [name for name in DEBUG_HEADERS if name in request.headers]
            if present:
                logger.warning(
                    "rejected request carrying development headers %s: %s %s",
                    ",".join(present),
                    request.method,
                    request.path,
                )
                return jsonify({"error": "debug_headers_rejected"}), 403
        if request.method == "OPTIONS":
            return make_response("", 204)
        return None

    @app.after_request
    def _after_request(response: Response) -> Response:
        return _apply_cors(response)

    @app.route("/billing/assets/<path:filename>")
    def billing_dashboard_asset(filename: str) -> Response:
        return send_from_directory(app.static_folder, filename, max_age=settings.dashboard_asset_cache_seconds)

    asset_versions = {
        item.name: hashlib.sha256(item.read_bytes()).hexdigest()[:12]
        for item in Path(app.static_folder).iterdir()
        if item.is_file()
    }

    @app.template_global()
    def dashboard_asset_url(filename: str) -> str:
        # A new page must never run with an old script from the browser's cache.
        return url_for("billing_dashboard_asset", filename=filename, v=asset_versions[filename])

    @app.route("/billing")
    def billing_dashboard_customer() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError as exc:
            logger.warning("customers lookup failed for customer dashboard: %s", exc)
            return make_response("Authentication backend unavailable.", 503)
        if not identity or not identity.get("user"):
            return _login_redirect()
        if not can_use_billing(identity):
            return make_response("Billing access required.", 403)
        return make_response(
            render_template(
                "dashboard.html",
                dashboard_title="NeuralMimicry Billing Intelligence",
                dashboard_kind="customer",
                dashboard_bootstrap=_dashboard_bootstrap("customer", identity=identity),
                dashboard_copy="Watch balances, settlement routes, token flow, and anomaly posture without leaving NeuralMimicry's billing boundary.",
                dashboard_kicker="Customer dashboard",
                dashboard_heading="Billing envelope and settlement activity",
                current_user=str(identity.get("user") or "").strip(),
                user_role=str(identity.get("role") or "user"),
                user_groups=identity.get("groups") or [],
                active_team_label=_active_team_label(identity),
                can_switch_dashboard=bool(identity.get("can_control_billing")),
                api_origin_hint=_api_origin_hint(),
            )
        )

    @app.route("/billing/admin")
    def billing_dashboard_admin() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError as exc:
            logger.warning("customers lookup failed for admin dashboard: %s", exc)
            return make_response("Authentication backend unavailable.", 503)
        if not identity or not identity.get("user"):
            return _login_redirect()
        if not can_control_billing(identity):
            return make_response("Billing control access required.", 403)
        return make_response(
            render_template(
                "dashboard.html",
                dashboard_title="NeuralMimicry Billing Control Plane",
                dashboard_kind="admin",
                dashboard_bootstrap=_dashboard_bootstrap("admin", identity=identity),
                dashboard_copy="Track portfolio movement, provider concentration, and the anomaly review queue from a chain-backed operator surface.",
                dashboard_kicker="Admin dashboard",
                dashboard_heading="Portfolio control and billing anomaly queue",
                current_user=str(identity.get("user") or "").strip(),
                user_role=str(identity.get("role") or "user"),
                user_groups=identity.get("groups") or [],
                active_team_label=_active_team_label(identity),
                can_switch_dashboard=True,
                api_origin_hint=_api_origin_hint(),
            )
        )

    @app.route("/api/health")
    def api_health() -> Response:
        return jsonify(
            {
                "status": "ok",
                "service": settings.service_name,
                "version": settings.version,
                "nmchain_enabled": bool(_chain()),
                "customers_enabled": bool(_customers()),
                "auth_open": settings.auth_open,
                "dev_mode": settings.dev_mode,
                "app_tokens_configured": sorted(settings.app_tokens.keys()),
            }
        )

    @app.route("/api/version")
    def api_version() -> Response:
        return jsonify({"service": settings.service_name, "version": settings.version})

    @app.route("/api/billing/dashboard/customer")
    def api_billing_dashboard_customer() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError as exc:
            logger.warning("customers lookup failed for customer dashboard api: %s", exc)
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_use_billing(identity):
            return jsonify({"error": "forbidden"}), 403
        try:
            payload = _customer_dashboard_payload(str(identity.get("user") or "").strip())
        except NmChainError as exc:
            logger.warning("customer dashboard lookup failed: %s", exc)
            return jsonify({"error": str(exc)}), 503
        return jsonify(payload)

    @app.route("/api/billing/dashboard/admin")
    def api_billing_dashboard_admin() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError as exc:
            logger.warning("customers lookup failed for admin dashboard api: %s", exc)
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_control_billing(identity):
            return jsonify({"error": "forbidden"}), 403
        try:
            payload = _admin_dashboard_payload()
        except NmChainError as exc:
            logger.warning("admin dashboard lookup failed: %s", exc)
            return jsonify({"error": str(exc)}), 503
        return jsonify(payload)

    @app.route("/api/billing/admin/infrastructure-budgets", methods=["GET", "POST"])
    def api_billing_infrastructure_budgets() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError:
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_control_billing(identity):
            return jsonify({"error": "forbidden"}), 403
        engine = _budget_engine()
        if not engine:
            return jsonify({"error": "billing_storage_unavailable"}), 503
        if request.method == "GET":
            return jsonify({"budgets": list_budgets(engine, _budget_limit(request.args.get("limit"), 100, 200))})
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "invalid_json_body"}), 400
        try:
            budget, idempotent = create_budget(engine, payload, str(identity["user"]))
        except BudgetError as exc:
            return _budget_failure(exc)
        return jsonify({"budget": budget, "idempotent": idempotent}), 200 if idempotent else 201

    @app.route("/api/billing/admin/infrastructure-budgets/<budget_id>/events")
    def api_billing_infrastructure_budget_events(budget_id: str) -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError:
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_control_billing(identity):
            return jsonify({"error": "forbidden"}), 403
        engine = _budget_engine()
        if not engine:
            return jsonify({"error": "billing_storage_unavailable"}), 503
        try:
            events = list_budget_events(engine, budget_id, _budget_limit(request.args.get("limit"), 200, 500))
        except BudgetError as exc:
            return _budget_failure(exc)
        if not events:
            return jsonify({"error": "budget_not_found"}), 404
        return jsonify({"events": events})

    @app.route("/api/billing/admin/infrastructure-budgets/<budget_id>/disable", methods=["POST"])
    def api_billing_disable_infrastructure_budget(budget_id: str) -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError:
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_control_billing(identity):
            return jsonify({"error": "forbidden"}), 403
        engine = _budget_engine()
        if not engine:
            return jsonify({"error": "billing_storage_unavailable"}), 503
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "invalid_json_body"}), 400
        try:
            budget, idempotent = disable_budget(
                engine,
                budget_id,
                payload.get("reason"),
                str(identity["user"]),
            )
        except BudgetError as exc:
            return _budget_failure(exc)
        return jsonify({"budget": budget, "idempotent": idempotent})

    @app.route("/api/tokens", methods=["GET", "POST"])
    def api_tokens() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError as exc:
            logger.warning("customers lookup failed: %s", exc)
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_use_billing(identity):
            return jsonify({"error": "forbidden", "details": "Billing access required."}), 403
        user = str(identity.get("user") or "").strip()
        try:
            snapshot = _user_snapshot(user)
        except NmChainError as exc:
            logger.warning("nmchain snapshot failed: %s", exc)
            return jsonify({"error": str(exc)}), 503

        if request.method == "GET":
            return jsonify(snapshot)

        payload = request.get_json(force=True, silent=True) or {}
        action = str(payload.get("action") or "review").strip().lower()
        username = str(payload.get("username") or user).strip()
        if action != "grant" and username and username != user:
            return jsonify({"error": "invalid_user", "details": "Username mismatch."}), 403
        if action == "review":
            return jsonify(snapshot)

        # Browser assertions are never evidence of payment or ledger authority.
        # Verified payment callbacks and trusted internal workflows own credits.
        if action in {"add", "refund", "sync", "cashout"}:
            return jsonify({
                "error": "verified_payment_required",
                "details": "Use checkout to buy tokens, or request a refund against an existing payment.",
            }), 409

        if action in {"grant", "transfer"}:
            password = str(payload.get("password") or "")
            if not password or not _verify_password(user, password):
                return jsonify({"error": "invalid_credentials", "details": "Password verification failed."}), 401

        chain = _require_chain()

        if action == "grant":
            if not can_control_billing(identity):
                return jsonify({"error": "forbidden", "details": "Billing control access required."}), 403
            target_user = str(payload.get("target_user") or payload.get("recipient") or payload.get("username") or "").strip()
            if not target_user:
                return jsonify({"error": "target_required", "details": "Target user is required."}), 400
            try:
                target_identity = _resolve_known_user(target_user)
            except CustomersClientError as exc:
                logger.warning("customers lookup failed for grant target %s: %s", target_user, exc)
                return jsonify({"error": "auth_unavailable"}), 503
            if not target_identity:
                return jsonify({"error": "target_not_found", "details": "Target user does not exist."}), 404
            target_user = str(target_identity.get("user") or target_user).strip() or target_user
            tokens = _parse_token_amount(payload.get("token_amount"))
            if tokens <= 0:
                return jsonify({"error": "invalid_amount", "details": "Token amount must be positive."}), 400
            meta = {
                "tokens": tokens,
                "granted_by": user,
                "note": payload.get("note") or payload.get("reason"),
                "source": payload.get("source") or "admin",
            }
            try:
                chain.apply_token(
                    "user",
                    target_user,
                    entry_type="grant",
                    delta=tokens,
                    request_id=f"billing-grant:{target_user}:{uuid.uuid4().hex}",
                    meta=meta,
                )
            except NmChainError as exc:
                logger.warning("grant failed: %s", exc)
                return jsonify({"error": str(exc)}), 503
            return jsonify({"message": "Free tokens granted.", "target": target_user, **_user_snapshot(target_user)})

        if action == "transfer":
            target_user = str(payload.get("target_user") or payload.get("recipient") or "").strip()
            if not target_user:
                return jsonify({"error": "target_required", "details": "Recipient user is required."}), 400
            if target_user == user:
                return jsonify({"error": "self_transfer_forbidden", "details": "Transfer recipient must be another user."}), 400
            tokens = _parse_token_amount(payload.get("token_amount"))
            if tokens <= 0:
                return jsonify({"error": "invalid_amount", "details": "Token amount must be positive."}), 400
            if tokens > int(snapshot.get("available") or snapshot.get("balance") or 0):
                return jsonify({"error": "insufficient_tokens", "details": "Not enough available tokens to transfer."}), 409
            try:
                target_identity = _resolve_known_user(target_user)
            except CustomersClientError as exc:
                logger.warning("customers lookup failed for transfer target %s: %s", target_user, exc)
                return jsonify({"error": "auth_unavailable"}), 503
            if not target_identity:
                return jsonify({"error": "target_not_found", "details": "Recipient user does not exist."}), 404
            target_user = str(target_identity.get("user") or target_user).strip() or target_user
            note = str(payload.get("note") or payload.get("reason") or "").strip() or None
            try:
                client_transfer_id = _client_request_id(payload, "transfer_id")
            except ValueError:
                return jsonify({"error": "invalid_request_id", "details": f"Transfer IDs are at most {MAX_CLIENT_REQUEST_ID_LENGTH} characters."}), 400
            # Bound to the sender, so a caller-chosen id can never collide
            # with another user's transfer or any other ledger operation.
            transfer_id = f"transfer:{user}:{client_transfer_id or uuid.uuid4().hex}"
            transfer_source = payload.get("source") or "portal"
            transfer_meta = {
                "tokens": tokens,
                "source": transfer_source,
                "transfer_id": transfer_id,
                "from_user": user,
                "to_user": target_user,
                "note": note,
            }
            try:
                outcome = _execute_transfer(chain, user, target_user, tokens, transfer_id, transfer_meta)
            except LedgerConflictError:
                return _ledger_conflict_response()
            except NmChainError as exc:
                if exc.code == "request_id_conflict":
                    return _ledger_conflict_response()
                logger.warning("transfer failed for %s: %s", transfer_id, exc)
                return jsonify({"error": str(exc)}), 503
            if outcome.get("error"):
                status = int(outcome.pop("status"))
                if outcome["error"] == "insufficient_tokens":
                    outcome.update(_user_snapshot(user))
                return jsonify(outcome), status
            paid_tokens = int(outcome["paid_tokens"])
            free_tokens = int(outcome["free_tokens"])
            used_total = int(outcome["tokens"])
            return jsonify(
                {
                    "message": f"Transferred {used_total} tokens to {target_user}.",
                    "transfer": {
                        "id": transfer_id,
                        "from_user": user,
                        "to_user": target_user,
                        "tokens": used_total,
                        "paid_tokens": paid_tokens,
                        "free_tokens": free_tokens,
                        "note": note,
                        "atomic": bool(outcome.get("atomic")),
                    },
                    "recipient": {
                        "user": target_user,
                        "identity": target_identity,
                        "snapshot": _user_snapshot(target_user),
                        "entry": outcome.get("recipient_entry"),
                    },
                    "entry": outcome.get("sender_entry"),
                    **_user_snapshot(user),
                }
            )

        if action == "debit":
            tokens = _parse_token_amount(payload.get("token_amount"))
            if tokens <= 0:
                return jsonify({"error": "invalid_amount", "details": "Token amount must be positive."}), 400
            meta = {
                "tokens": tokens,
                "source": payload.get("source") or "api",
                "note": payload.get("note") or payload.get("reason"),
                "operation": payload.get("operation"),
                "workspace_id": payload.get("workspace_id"),
            }
            try:
                client_request_id = _client_request_id(payload, "request_id", "operation_id")
            except ValueError:
                return jsonify({"error": "invalid_request_id", "details": f"Request IDs are at most {MAX_CLIENT_REQUEST_ID_LENGTH} characters."}), 400
            request_id = _browser_request_id(user, "debit", client_request_id)
            try:
                result = chain.apply_token("user", user, entry_type="debit", delta=-tokens, request_id=request_id, meta=meta)
                entry = verified_entry(result, scope="user", account_id=user, entry_types={"debit"})
            except NmChainError as exc:
                if exc.is_conflict:
                    return _ledger_conflict_response()
                logger.warning("debit failed: %s", exc)
                return jsonify({"error": str(exc)}), 503
            shortfall = int(entry.get("shortfall") or 0)
            used_total = abs(int(entry.get("delta") or 0))
            if shortfall > 0 or used_total < tokens:
                return jsonify(
                    {
                        "error": "insufficient_tokens",
                        "details": "Not enough tokens to debit.",
                        "requested": tokens,
                        "used": used_total,
                        "shortfall": max(shortfall, tokens - used_total),
                        **_user_snapshot(user),
                    }
                ), 409
            return jsonify({"message": "Tokens debited.", "entry": entry, **_user_snapshot(user)})

        return jsonify({"error": "invalid_action"}), 400

    @app.route("/api/tokens/ledger")
    def api_tokens_ledger() -> Response:
        try:
            identity = _identity_from_request()
        except CustomersClientError as exc:
            logger.warning("customers lookup failed: %s", exc)
            return jsonify({"error": "auth_unavailable"}), 503
        if not identity or not identity.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        if not can_use_billing(identity):
            return jsonify({"error": "forbidden"}), 403
        target = str(request.args.get("user") or "").strip()
        user = str(identity.get("user") or "").strip()
        if target:
            if not can_control_billing(identity):
                return jsonify({"error": "forbidden"}), 403
            user = target
        try:
            limit = int(request.args.get("limit") or 50)
        except Exception:
            limit = 50
        limit = max(1, min(limit, 500))
        try:
            payload = _ledger_entries("user", user, limit)
        except NmChainError as exc:
            logger.warning("ledger lookup failed: %s", exc)
            return jsonify({"error": str(exc)}), 503
        return jsonify({"entries": payload.get("entries") if isinstance(payload, dict) else []})

    @app.route("/api/internal/infrastructure/budget-holds", methods=["POST"])
    @require_app_token
    def api_internal_infrastructure_budget_hold() -> Response:
        if request.environ.get("nm.app_actor") != "conductor":
            return jsonify({"error": "forbidden"}), 403
        engine = _budget_engine()
        if not engine:
            return jsonify({"error": "billing_storage_unavailable"}), 503
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "invalid_json_body"}), 400
        try:
            hold, idempotent = create_hold(engine, payload, "conductor")
        except BudgetError as exc:
            return _budget_failure(exc)
        return jsonify({"hold": hold, "idempotent": idempotent}), 200 if idempotent else 201

    @app.route("/api/internal/infrastructure/budget-holds/<hold_id>")
    @require_app_token
    def api_internal_infrastructure_budget_hold_status(hold_id: str) -> Response:
        if request.environ.get("nm.app_actor") not in {"conductor", "continuum"}:
            return jsonify({"error": "forbidden"}), 403
        engine = _budget_engine()
        if not engine:
            return jsonify({"error": "billing_storage_unavailable"}), 503
        try:
            hold = get_hold(engine, hold_id)
        except BudgetError as exc:
            return _budget_failure(exc)
        if not hold:
            return jsonify({"error": "hold_not_found"}), 404
        return jsonify({"hold": hold})

    @app.route("/api/internal/infrastructure/budget-holds/<hold_id>/reconcile", methods=["POST"])
    @require_app_token
    def api_internal_infrastructure_budget_hold_reconcile(hold_id: str) -> Response:
        if request.environ.get("nm.app_actor") != "continuum":
            return jsonify({"error": "forbidden"}), 403
        engine = _budget_engine()
        if not engine:
            return jsonify({"error": "billing_storage_unavailable"}), 503
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "invalid_json_body"}), 400
        try:
            hold, idempotent = reconcile_hold(engine, hold_id, payload, "continuum")
        except BudgetError as exc:
            return _budget_failure(exc)
        return jsonify({"hold": hold, "idempotent": idempotent}), 200

    @app.route("/api/internal/accounts/<scope>/<account_id>")
    @require_app_token
    def api_internal_account_snapshot(scope: str, account_id: str) -> Response:
        try:
            return jsonify(_account_snapshot(scope, account_id))
        except NmChainError as exc:
            logger.warning("internal snapshot failed: %s", exc)
            return jsonify({"error": str(exc)}), 503

    @app.route("/api/internal/accounts/<scope>/<account_id>/ledger")
    @require_app_token
    def api_internal_account_ledger(scope: str, account_id: str) -> Response:
        try:
            limit = int(request.args.get("limit") or 50)
        except Exception:
            limit = 50
        limit = max(1, min(limit, 500))
        try:
            return jsonify(_ledger_entries(scope, account_id, limit))
        except NmChainError as exc:
            logger.warning("internal ledger failed: %s", exc)
            return jsonify({"error": str(exc)}), 503

    @app.route("/api/internal/accounts/<scope>/<account_id>/events", methods=["POST"])
    @require_app_token
    def api_internal_account_event(scope: str, account_id: str) -> Response:
        payload = request.get_json(force=True, silent=True) or {}
        entry_type = str(payload.get("entry_type") or payload.get("type") or "").strip().lower()
        if not entry_type:
            return jsonify({"error": "entry_type_required"}), 400
        try:
            delta = int(payload.get("delta") or 0)
        except Exception:
            return jsonify({"error": "invalid_delta"}), 400
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        request_id = str(payload.get("request_id") or "").strip() or None
        if request_id and request_id.startswith(BILLING_REQUEST_ID_PREFIXES):
            # These namespaces belong to Billing's own browser, transfer,
            # grant and card-settlement operations (IDPAY-G01).
            return jsonify({"error": "reserved_request_id", "details": "This request ID namespace is reserved for Billing."}), 400
        try:
            result = _require_chain().apply_token(scope, account_id, entry_type=entry_type, delta=delta, request_id=request_id, meta=meta)
            verified_entry(result, scope=scope, account_id=account_id, entry_types={entry_type})
        except NmChainError as exc:
            if exc.is_conflict:
                return _ledger_conflict_response()
            logger.warning("internal token event failed: %s", exc)
            return jsonify({"error": str(exc)}), 503
        return jsonify(result)

    @app.route("/api/internal/payments", methods=["POST"])
    @require_app_token
    def api_internal_payment() -> Response:
        payload = request.get_json(force=True, silent=True) or {}
        user_id = str(payload.get("user_id") or payload.get("user") or "").strip()
        try:
            tokens = int(payload.get("tokens") or 0)
        except Exception:
            tokens = 0
        if not user_id or tokens <= 0:
            return jsonify({"error": "user_id_and_positive_tokens_required"}), 400
        request_id = str(payload.get("request_id") or "").strip() or None
        if request_id and request_id.startswith(BILLING_REQUEST_ID_PREFIXES):
            return jsonify({"error": "reserved_request_id", "details": "This request ID namespace is reserved for Billing."}), 400
        try:
            result = _require_chain().capture_payment(
                user_id,
                tokens=tokens,
                amount_minor=_safe_int(payload.get("amount_minor")),
                currency=str(payload.get("currency") or "").strip() or None,
                provider=str(payload.get("provider") or "").strip() or None,
                payment_id=str(payload.get("payment_id") or "").strip() or None,
                checkout_flow=str(payload.get("checkout_flow") or "").strip() or None,
                request_id=request_id,
                meta=payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
            )
            verified_entry(result, scope="user", account_id=user_id, entry_types={"topup"}, allow_adjust=False)
        except NmChainError as exc:
            if exc.is_conflict:
                return _ledger_conflict_response()
            logger.warning("internal payment failed: %s", exc)
            return jsonify({"error": str(exc)}), 503
        return jsonify(result)

    return app


def _safe_int(value: Any) -> Optional[int]:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except Exception:
        return None


def main() -> None:
    logging.basicConfig(
        level=os.getenv("BILLING_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    app = create_app()
    settings = app.extensions["nm_settings"]
    app.run(host=settings.host, port=settings.port)
