"""Thin HTTP client for the private nmchain service."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, FrozenSet, Iterable, Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

# How long a /health feature list is trusted before it is fetched again.
FEATURE_CACHE_SECONDS = 60.0

# nmchain features Billing relies on when present.
FEATURE_ATOMIC_TRANSFER = "atomic_transfer_v1"
FEATURE_REQUEST_CONFLICT = "request_conflict_v1"

_SCOPE_ALIASES = {"users": "user", "personal": "user", "teams": "team", "service": "system"}


class NmChainError(RuntimeError):
    """Raised when the nmchain service cannot satisfy a request.

    ``status`` is the HTTP status nmchain answered with (``None`` when the
    request never got a response) and ``code`` its ``error`` field, for
    example ``request_id_conflict`` or ``insufficient_tokens``. ``str(exc)``
    stays the human-readable message, as before.
    """

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        code: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = dict(payload or {})

    @property
    def is_conflict(self) -> bool:
        """True for a business-rule refusal (HTTP 409), not an outage."""
        return self.status == 409


class LedgerConflictError(NmChainError):
    """A ledger response does not belong to the operation that was sent.

    nmchain releases before ``request_conflict_v1`` answer a reused request
    id with ``duplicate: true`` and whatever entry the id first created, or
    none. Treating that as success let one operation pre-claim another's id
    (IDPAY-G01), so callers verify the entry with :func:`verified_entry`.
    """

    def __init__(self, message: str = "request_id_conflict") -> None:
        super().__init__(message, status=409, code="request_id_conflict")


def _normalize_scope(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    return _SCOPE_ALIASES.get(cleaned, cleaned)


def verified_entry(
    result: Dict[str, Any],
    *,
    account_id: str,
    entry_types: Iterable[str],
    scope: Optional[str] = None,
    allow_adjust: bool = True,
) -> Dict[str, Any]:
    """Return the ledger entry of ``result`` after checking it is ours.

    The entry must be on ``scope``/``account_id`` and have one of
    ``entry_types``. ``adjust`` is accepted unless ``allow_adjust`` is false,
    because nmchain records a zero-effect mutation, such as a blocked debit,
    as ``adjust``; credits that must have moved tokens pass ``False``. A
    duplicate without an entry is a conflict. Raises
    :class:`LedgerConflictError` otherwise.
    """
    entry = result.get("entry") if isinstance(result, dict) else None
    if not isinstance(entry, dict):
        if isinstance(result, dict) and result.get("duplicate"):
            raise LedgerConflictError("duplicate ledger response without an entry")
        return {}
    entry_account = str(entry.get("account_id") or "").strip()
    if entry_account and entry_account != str(account_id or "").strip():
        raise LedgerConflictError("ledger entry belongs to another account")
    entry_scope = _normalize_scope(entry.get("account_scope") or entry.get("scope"))
    if scope and entry_scope and entry_scope in {"user", "team", "system"} and entry_scope != _normalize_scope(scope):
        raise LedgerConflictError("ledger entry belongs to another account scope")
    entry_type = str(entry.get("type") or entry.get("entry_type") or "").strip().lower()
    allowed = {str(item).strip().lower() for item in entry_types}
    if allow_adjust:
        allowed.add("adjust")
    if entry_type and entry_type not in allowed:
        raise LedgerConflictError("ledger entry has an unexpected type")
    return entry


class NmChainClient:
    def __init__(
        self,
        base_url: str,
        *,
        app_id: str = "billing",
        api_token: Optional[str] = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.app_id = app_id.strip() or "refiner"
        self.api_token = (api_token or "").strip() or None
        self.timeout = max(1.0, float(timeout))
        self._session = requests.Session()
        self._features: Optional[FrozenSet[str]] = None
        self._features_at = 0.0
        self._features_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> Optional["NmChainClient"]:
        base_url = _env_first("BILLING_CHAIN_API_BASE", "NMCHAIN_API_BASE")
        if not base_url:
            return None
        timeout_raw = _env_first("BILLING_CHAIN_TIMEOUT", "NMCHAIN_TIMEOUT", default="10")
        try:
            timeout = float(timeout_raw)
        except Exception:
            timeout = 10.0
        return cls(
            base_url,
            app_id=_env_first("BILLING_CHAIN_APP_ID", "NMCHAIN_APP_ID", default="billing"),
            api_token=_env_first("BILLING_CHAIN_API_TOKEN", "NMCHAIN_API_TOKEN"),
            timeout=timeout,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health", require_auth=False)

    def features(self) -> FrozenSet[str]:
        """The ``features`` nmchain advertises on ``/health``, cached briefly.

        A failed lookup is not cached and yields the last known set (or an
        empty one), so callers fall back to behaviour every release supports.
        """
        now = time.monotonic()
        with self._features_lock:
            if self._features is not None and now - self._features_at < FEATURE_CACHE_SECONDS:
                return self._features
        try:
            payload = self.health()
        except NmChainError as exc:
            logger.warning("nmchain feature lookup failed: %s", exc)
            return self._features or frozenset()
        raw = payload.get("features") if isinstance(payload, dict) else None
        features = frozenset(str(item) for item in raw) if isinstance(raw, list) else frozenset()
        with self._features_lock:
            self._features = features
            self._features_at = now
        return features

    def chain_status(self) -> Dict[str, Any]:
        return self._request("GET", "/api/chain")

    def list_blocks(self, *, limit: int = 20) -> Dict[str, Any]:
        limit_val = max(1, min(int(limit), 200))
        return self._request("GET", "/api/blocks", params={"limit": limit_val})

    def upsert_identity(
        self,
        user_id: str,
        *,
        role: Optional[str] = None,
        email: Optional[str] = None,
        provider: Optional[str] = None,
        subject: Optional[str] = None,
        request_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/api/events/identity",
            json_body={
                "request_id": request_id,
                "user_id": user_id,
                "role": role,
                "email": email,
                "provider": provider,
                "subject": subject,
                "meta": meta or {},
            },
        )

    def observe_login(
        self,
        user_id: str,
        *,
        system: str,
        auth_mode: Optional[str] = None,
        session_id: Optional[str] = None,
        remote_addr: Optional[str] = None,
        request_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/api/events/login",
            json_body={
                "request_id": request_id,
                "user_id": user_id,
                "system": system,
                "auth_mode": auth_mode,
                "session_id": session_id,
                "remote_addr": remote_addr,
                "meta": meta or {},
            },
        )

    def capture_payment(
        self,
        user_id: str,
        *,
        tokens: int,
        amount_minor: Optional[int] = None,
        currency: Optional[str] = None,
        provider: Optional[str] = None,
        payment_id: Optional[str] = None,
        checkout_flow: Optional[str] = None,
        request_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/api/events/payment",
            json_body={
                "request_id": request_id,
                "user_id": user_id,
                "tokens": int(tokens),
                "amount_minor": amount_minor,
                "currency": currency,
                "provider": provider,
                "payment_id": payment_id,
                "checkout_flow": checkout_flow,
                "meta": meta or {},
            },
        )

    def apply_token(
        self,
        scope: str,
        account_id: str,
        *,
        entry_type: str,
        delta: int,
        request_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/api/events/token",
            json_body={
                "request_id": request_id,
                "account_scope": scope,
                "account_id": account_id,
                "entry_type": entry_type,
                "delta": int(delta),
                "meta": meta or {},
            },
        )

    def transfer_tokens(
        self,
        *,
        from_scope: str,
        from_account_id: str,
        to_scope: str,
        to_account_id: str,
        tokens: int,
        request_id: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Move tokens between two accounts in one ledger transaction.

        Needs the ``atomic_transfer_v1`` feature. A shortfall raises
        :class:`NmChainError` with ``code == "insufficient_tokens"`` and
        writes nothing. The response carries ``entry`` (sender) and
        ``counterparty_entry`` (recipient).
        """
        return self._request(
            "POST",
            "/api/events/transfer",
            json_body={
                "request_id": request_id,
                "from_scope": from_scope,
                "from_account_id": from_account_id,
                "to_scope": to_scope,
                "to_account_id": to_account_id,
                "tokens": int(tokens),
                "meta": meta or {},
            },
        )

    def account_snapshot(self, scope: str, account_id: str) -> Dict[str, Any]:
        return self._request(
            "GET",
            f"/api/accounts/{quote(scope.strip())}/{quote(account_id.strip())}",
        )

    def ledger_entries(self, scope: str, account_id: str, *, limit: int = 50) -> Dict[str, Any]:
        limit_val = max(1, min(int(limit), 500))
        return self._request(
            "GET",
            f"/api/accounts/{quote(scope.strip())}/{quote(account_id.strip())}/ledger",
            params={"limit": limit_val},
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        require_auth: bool = True,
    ) -> Dict[str, Any]:
        headers = {"Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if self.api_token and require_auth:
            headers["Authorization"] = f"Bearer {self.api_token}"

        url = f"{self.base_url}{path if path.startswith('/') else '/' + path}"
        try:
            response = self._session.request(
                method=method.upper(),
                url=url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise NmChainError(f"nmchain request failed: {exc}") from exc

        try:
            payload = response.json()
        except ValueError:
            payload = {"error": response.text or "invalid_json_response"}

        if not response.ok:
            message = None
            code = None
            if isinstance(payload, dict):
                message = payload.get("error") or payload.get("message")
                code = str(payload.get("error") or "").strip() or None
            raise NmChainError(
                str(message or f"nmchain returned {response.status_code}"),
                status=response.status_code,
                code=code,
                payload=payload if isinstance(payload, dict) else None,
            )

        if not isinstance(payload, dict):
            raise NmChainError("nmchain response was not a JSON object")
        return payload


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value is None:
            continue
        value = value.strip()
        if value:
            return value
    return default
