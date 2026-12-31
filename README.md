# Billing

## Sponsor NeuralMimicry

This service provides open, auditable token accounting, payment capture, and ledger primitives for the NeuralMimicry platform — designed from the outset to be deployable independently of any single product. NeuralMimicry is an independent open-source initiative and we rely on community support to sustain this work.

**[☕ Support us on Crowdfunder](https://www.crowdfunder.co.uk/p/qr/aWggxwPW?utm_campaign=sharemodal&utm_medium=referral&utm_source=shortlink)**

---

Billing is NeuralMimicry's dedicated token and settlement service.
It owns account balances, ledger reads, payment capture, token grants/debits/cashouts, and the internal account APIs used by Refiner.

## Why this repo exists

The billing and token-ledger code was extracted from Refiner so token accounting can be deployed, audited, and evolved independently from workflow execution.

The service split is now:

- Refiner: `${NM_LOCAL_REPO_ROOT}/rag_demo`
- Customers: `${NM_LOCAL_REPO_ROOT}/customers`
- Billing: `${NM_LOCAL_REPO_ROOT}/billing`
- nmstt: `${NM_LOCAL_REPO_ROOT}/nmstt`
- nmchain: `${NM_LOCAL_REPO_ROOT}/nmchain`

The public website still talks to `https://api.neuralmimicry.ai`.
Refiner remains the single public backend origin and proxies user-facing token routes to Billing.

## Topology

Public traffic:

1. `https://neuralmimicry.ai` renders the commercial frontend
2. The frontend calls `https://api.neuralmimicry.ai`
3. Traffic enters through the edge proxy
4. Internal routing continues to the cluster gateway and the tenant Kubernetes workloads
5. Refiner proxies `/api/tokens` and `/api/tokens/ledger` to Billing when configured

Internal service dependencies:

- Billing resolves browser identity through Customers `/api/session`
- Billing verifies passwords through Customers `/api/internal/credentials/verify`
- Billing writes ledger, payment, and identity-linked events to nmchain
- Refiner calls Billing internal account/event/payment endpoints with a Customers-issued service-account bearer token for non-browser workflows

## Responsibilities

Billing owns:

- personal token balance review
- token purchase capture
- token grants and cash-out accounting
- token reservation, debit, release, and sync writes initiated by Refiner
- personal and team account snapshots
- personal and team ledger reads

Billing does not own:

- account registration or login
- browser session cookies
- job execution orchestration
- speech-to-text

## API surface

Public routes:

- `GET /billing`
- `GET /billing/admin`
- `GET /billing/assets/<filename>`
- `GET /api/billing/dashboard/customer`
- `GET /api/billing/dashboard/admin`
- `GET /api/health`
- `GET /api/version`
- `GET|POST /api/tokens`
- `GET /api/tokens/ledger`

Internal routes protected by trusted internal bearer tokens:

- `GET /api/internal/accounts/<scope>/<account_id>`
- `GET /api/internal/accounts/<scope>/<account_id>/ledger`
- `POST /api/internal/accounts/<scope>/<account_id>/events`
- `POST /api/internal/payments`

## Ledger model

Billing treats nmchain as the ledger of record.
The service normalizes the chain response into the token-account payloads already expected by the existing frontend and Refiner code.

Important behaviour preserved from the embedded implementation:

- balances do not go negative
- shortfalls are tracked explicitly
- personal and team scopes are separate
- free grants are tracked separately from paid balances
- public token routes remain backward compatible for the website and Refiner UI

### Ledger request ids

Every ledger write carries a `request_id`, which nmchain uses for idempotency. Billing owns these id namespaces:

| Namespace | Minted for |
|---|---|
| `browser:<user>:debit:<key>` | `POST /api/tokens` `action=debit`. `<key>` is the caller's `request_id`/`operation_id` (at most 128 characters), or a random id. |
| `transfer:<user>:<key>` | `POST /api/tokens` `action=transfer`. `<key>` is the caller's `transfer_id`, or a random id. |
| `billing-grant:...` | admin grants |
| `cardstream-sale:...`, `cardstream-refund-debit:...`, `cardstream-refund-restore:...` | card settlement |

- **Browser ids are never forwarded raw.** A browser-chosen id is always rewritten into the caller's own namespace. A retry with the same key is still idempotent, but the id can never match a Refiner job id (`job-debit:...`), a refund clawback or a sale (IDPAY-G01).
- **Internal namespaces are protected.** Internal callers (`/api/internal/accounts/.../events`, `/api/internal/payments`) keep sending their own ids, such as Refiner's `job-reserve`, `job-release` and `job-debit`. They get `400 reserved_request_id` for any id in a Billing namespace.
- **Every ledger response is verified.** It must name this account and the expected entry type. A reused id answered with another operation's entry, or with none, is refused as `409 request_id_conflict`, never reported as success. nmchain releases with `request_conflict_v1` return that 409 themselves; for older releases Billing detects it from the response.

### Transfers

`action=transfer` uses nmchain's atomic `POST /api/events/transfer` when `/health` advertises `atomic_transfer_v1`. The sender's debit and the recipient's credit then commit in one ledger transaction; a shortfall writes nothing and returns `409 insufficient_tokens`.

Against an older nmchain, Billing falls back to two legs with distinct ids (`<transfer>:out`, `<transfer>:in`):
- it verifies the credit, retrying once after a lost response;
- it reverses the debit (`<transfer>:rollback`) if the credit is refused.

Before this change both legs shared one id. nmchain then deduplicated the credit away, so recipients were never paid (IDPAY-G04). The response's `transfer.atomic` reports which path was used.

Ledger entries written before this release are unchanged. A one-off audit is recommended: look for `transfer_out` entries without a matching `transfer_in`, and for job or refund ids first used by a browser debit.

## Authentication and authorisation

Billing uses two modes of identity verification:

- browser/user routes call Customers `/api/session`
- protected internal mutation routes require either a Billing app token or a trusted Customers-issued service-account token
  - The token's `service_key` must match the internal allow-list (the `BILLING_APP_TOKENS` names).
  - Customers must also mark the account with the explicit claim `internal_service: true`. Only admins or the operator bootstrap can set that claim. The name alone is not trust, because a delegated group manager could otherwise create a service account called `billing` or `refiner` (IDPAY-G03).
  - A Customers release that does not send `internal_service` yet is still trusted by name, so a rolling upgrade keeps working. Once Customers sends the field, any value other than `true` is refused.

Password-protected actions such as top-up confirmation, grants, and cashouts use Customers `/api/internal/credentials/verify` so password truth stays in the identity service.

Billing now consumes the resolved `service_access` contract emitted by Customers instead of relying only on `role == admin`.

Load-bearing service checks:

- `billing:use` is required for customer dashboard, token balance, token ledger, transfer, top-up, and cash-out flows
- `billing:control` is required for the operator/admin dashboard and token grants

Compatibility behaviour during rollout:

- if Customers already returns `service_access`, Billing uses it directly
- if Billing is pointed at an older Customers payload without `service_access`, authenticated human users still fall back to `billing:use`
- Customers-issued service-account bearer tokens never inherit that human fallback and must be granted `service_access.billing` explicitly
- global `admin` role or `admin` group still fall back to `billing:control`
- development headers (`X-Debug-User`, `X-Debug-Role`, `X-Debug-Groups`, `X-Debug-Active-Team`, `X-Debug-Service-Access`) are read only in local development mode (`BILLING_AUTH_OPEN=1` with `BILLING_DEV_MODE=1`); in every other mode a request carrying any of them gets `403 debug_headers_rejected`

## Billing Intelligence dashboards

The service now exposes a dedicated NeuralMimicry-branded billing dashboard surface for both customer and operator use.

Customer-facing routes:

- `GET /billing`
- `GET /api/billing/dashboard/customer`

Admin/operator routes:

- `GET /billing/admin`
- `GET /api/billing/dashboard/admin`

Dashboard assets:

- `GET /billing/assets/dashboard.css`
- `GET /billing/assets/dashboard.js`

Design and runtime characteristics:

- browser-facing HTML and assets are namespaced under `/billing` so Refiner can proxy them cleanly from `https://api.neuralmimicry.ai`
- customer views show balance posture, statement periods, payment methods, transactions, service mix, and anomaly posture
- admin views add recent portfolio state, settlement concentration, highest-movement accounts, and an anomaly review queue
- transaction and statement exports stay first-party and browser-generated; no third-party dashboard runtime is required

### Anomaly engine

Billing dashboards do not use generic off-the-shelf anomaly widgets.
They combine NeuralMimicry-native approaches instead:

- a Tracey-style fuzzy scorer with type-n uncertainty envelopes for spend, settlement, provider churn, shortfall, dormancy, and reserve pressure
- an AARNN-inspired compact recurrent scorer (`NeuromimicPulseModel`) that tracks behavioural drift, activation, and novelty across recent billing sequences
- a fused posture model that produces risk, confidence, top signals, and operator actions for customer and admin dashboards alike

Load-bearing implementation files:

- `${NM_LOCAL_REPO_ROOT}/billing/billing_service/dashboard_anomaly.py`
- `${NM_LOCAL_REPO_ROOT}/billing/billing_service/dashboard_analytics.py`
- `${NM_LOCAL_REPO_ROOT}/billing/billing_service/templates/dashboard.html`
- `${NM_LOCAL_REPO_ROOT}/billing/billing_service/static/dashboard.css`
- `${NM_LOCAL_REPO_ROOT}/billing/billing_service/static/dashboard.js`

## Auditing with nmchain

Billing writes the load-bearing financial and ledger events into nmchain:

- token mutations
- payment capture
- identity-linked balance updates

That creates an auditable chain between:

- who the user is, from Customers
- what service was used, from Refiner/nmstt
- what balance changed, from Billing
- what immutable event was recorded, from nmchain

Billing remains stateless for balance truth because the ledger of record is nmchain.
Relevant relational customer/session records continue to live in Customers, backed by the Continuum Postgres tenant service.
For the wider split platform, any future Billing-owned relational records such as operator review notes, report scheduling state, or settlement workflow state should use the same Continuum Postgres tenant service rather than pod-local files.
Any durable Billing-side artefacts that must survive pod replacement should use the Continuum NFS-backed shared storage, not container-local paths.
The current dashboard implementation does not introduce a new durable store because:

- immutable financial/accounting truth already lives in nmchain
- identity-linked relational truth already lives in Customers/Postgres
- dashboard exports are generated client-side rather than persisted inside Billing pods

## Subscriptions and entitlements

Billing records plan subscriptions for hosted services (the hosted AARNN
brains first) and answers what each customer is entitled to. Hosted services
enforce the limits; they never decide them.

- Plans are configuration: `BILLING_PLANS_JSON`, a list of
  `{id, service, name, amount_minor, currency: "GBP", interval: "month"|"year",
  limits: {max_networks, max_neurons_per_network, max_running_networks,
  max_devices}, description?, features?}`. A zero limit allows nothing.
- `GET /api/billing/plans[?service=aarnn]` (public) lists the plans and whether
  subscribing is available.
- `POST /api/billing/subscriptions` (`billing:use`) with `{plan_id,
  idempotency_key, accept_terms: true, policy_version}` subscribes. A customer
  holds at most one live subscription per service (a partial unique index
  enforces it across workers). `GET /api/billing/subscriptions[/<id>]` lists
  them; `POST /api/billing/subscriptions/<id>/cancel` with
  `{at_period_end?: bool}` cancels. Every change is an append-only row in
  `billing_subscription_events`.
- `GET /api/internal/entitlements/<user>?service=aarnn` (app token) returns
  `{active, plan_id, subscription_id, status, current_period_end, limits}`;
  without a live subscription `active` is false and every limit is zero.
- `GET /api/billing/admin/subscriptions` (`billing:control`) lists all.

Payment: the only provider built is `sandbox`, which activates a subscription
without charging anything. It needs both `BILLING_SUBSCRIPTION_PROVIDER=sandbox`
and `BILLING_SANDBOX_MODE=1`, and it switches itself off when Cardstream
credentials are configured, so it cannot give away a production plan. With no
provider, subscribing returns 503 `subscriptions_unavailable`. Recurring card
payment (provider, mandate model, renewals and dunning) is an open decision.
Terms come from `BILLING_SUBSCRIPTION_TERMS_URL` and
`BILLING_SUBSCRIPTION_POLICY_VERSION`, falling back to `BILLING_TERMS_URL` and
`BILLING_POLICY_VERSION`.

## Configuration

Core runtime variables:

- `BILLING_HOST`
- `BILLING_PORT`
- `BILLING_TOKEN_BTC_RATE`
- `BILLING_APP_TOKENS`
- `BILLING_REQUIRE_CUSTOMERS`
- `BILLING_AUTH_OPEN` (development only; see below)
- `BILLING_DEV_MODE` (explicit development flag; required by `BILLING_AUTH_OPEN`)
- `BILLING_ENVIRONMENT` (set `production` in production; `NM_ENVIRONMENT=production` is honoured too)
- `BILLING_CORS_ORIGINS`

Customers integration:

- `BILLING_CUSTOMERS_API_BASE`
- `BILLING_CUSTOMERS_API_TOKEN` (prefer the Billing Customers-issued service-account token; legacy app tokens remain accepted)
- `BILLING_CUSTOMERS_TIMEOUT`

nmchain integration:

- `BILLING_CHAIN_API_BASE`
- `BILLING_CHAIN_API_TOKEN` (prefer the Billing Customers-issued service-account token when nmchain is using central session validation)
- `BILLING_CHAIN_APP_ID`
- `BILLING_CHAIN_TIMEOUT`

Shared site context:

- `NEURALMIMICRY_SITE_BASE`

Dashboard tuning:

- `BILLING_DASHBOARD_LEDGER_LIMIT`
- `BILLING_DASHBOARD_BLOCK_LIMIT`
- `BILLING_DASHBOARD_ACCOUNT_LIMIT`
- `BILLING_DASHBOARD_ASSET_CACHE_SECONDS`
- `BILLING_ANOMALY_FUZZY_ENABLED`
- `BILLING_ANOMALY_FUZZY_ORDER`
- `BILLING_ANOMALY_FUZZY_UNCERTAINTY`
- `BILLING_ANOMALY_FUZZY_EDGE_BIAS`
- `BILLING_ANOMALY_FUZZY_AARNN_WEIGHT`
- `BILLING_ANOMALY_FUZZY_SECURITY_WEIGHT`
- `BILLING_ANOMALY_NEURO_RECURRENCE`
- `BILLING_ANOMALY_NEURO_DRIFT_WEIGHT`
- `BILLING_ANOMALY_NEURO_ACTIVATION_WEIGHT`
- `BILLING_ANOMALY_NEURO_NOVELTY_WEIGHT`
- `BILLING_ANOMALY_MIN_RISK`
- `BILLING_ANOMALY_MIN_CONFIDENCE`

## Local development

Billing targets Python 3.13.

Create a virtual environment and install the package:

```bash
python3.13 -m venv .venv
. .venv/bin/activate
pip install -e .[dev]
```

Development example using an open auth stub:

```bash
export BILLING_APP_TOKENS='refiner=dev-refiner-token'
export BILLING_DEV_MODE=1
export BILLING_AUTH_OPEN=1
export BILLING_CHAIN_API_BASE='http://127.0.0.1:9080'
export BILLING_CHAIN_API_TOKEN='dev-chain-token'
python -m billing_service
```

Health check:

```bash
curl http://127.0.0.1:5020/api/health
```

### Development mode can never run in production

Open auth trusts `X-Debug-*` request headers for the caller's identity and service access, so a reachable open-auth Billing hands `billing:control` to anyone. Billing therefore refuses to start (it raises `UnsafeConfigurationError` before serving a request) when:

- `BILLING_AUTH_OPEN` is set without the explicit `BILLING_DEV_MODE=1` flag; or
- `BILLING_DEV_MODE` or `BILLING_AUTH_OPEN` is set and any production marker is present:
  - the image build profile file `/etc/neuralmimicry/billing-build-profile` says anything other than `development`/`dev`/`test` (or cannot be read); every image built from the `Containerfile` writes `production` there unless the build passes `--build-arg BILLING_BUILD_PROFILE=development`;
  - `BILLING_ENVIRONMENT` or `NM_ENVIRONMENT` is `production` or `prod`.

Outside development mode, requests that carry any `X-Debug-*` header Billing knows are answered `403 {"error": "debug_headers_rejected"}` and logged. The edge proxy guard that rejects `X-Debug-Service-Access` stays in place as defence in depth.

`/api/health` reports `auth_open` and `dev_mode`.

A local development image:

```bash
podman build --build-arg BILLING_BUILD_PROFILE=development -t billing:dev -f Containerfile .
```

## Container build

```bash
podman build -t ghcr.io/neuralmimicry/billing:latest -f Containerfile .
```

The image and CI install exact package versions, checked by hash, from `requirements.txt`, `requirements-dev.txt` and `requirements-build.txt`. `pyproject.toml` still says which versions are allowed.

```bash
scripts/update-pins.sh          # newest allowed versions and newest base image
scripts/update-pins.sh --keep   # after a change to the dependencies in pyproject.toml
```

Commit the result and open a pull request. CI fails when the files do not fit `pyproject.toml`.

## Continuum deployment

Tenant playbook:

- `${SWARMHPC_ROOT}/swarmhpc/ansible/continuum_tenant_billing_site.yml`

Role:

- `roles/continuum_tenant_billing`

Deployment defaults assume:

- internal service URL `http://billing.billing.svc.cluster.local:5020`
- a generated `refiner` app token for compatibility and a Customers-issued `refiner` service-account token for primary internal account/event/payment calls
- infrastructure budget routes accept only the internal `conductor` token for holds and `continuum` token for provider-cost reconciliation; these must be added through the existing secret-management path before integration
- Customers reachable at `http://customers.customers.svc.cluster.local:5010`
- nmchain reachable at `http://nmchain.nmchain.svc.cluster.local:9080`

## Upgrade order (IDPAY-G01, G03, G04)

1. **Deploy Customers first** (customers PR "identity trust and sessions"). Then check that Refiner's, Conductor's and the other internal service-account tokens report `internal_service: true` on Customers `/api/session`. If an internal caller authenticates with a service account an admin created by hand, recreate or flag it as internal, or it will lose access once Customers sends the claim.
2. **Then deploy nmchain and Billing**, in either order. Billing feature-detects `atomic_transfer_v1` and `request_conflict_v1`. No configuration change is needed in Billing.
3. Refiner's internal job ids are unchanged. A Refiner job debit that now collides with an earlier operation gets a 409 instead of a silent duplicate. Refiner currently logs that and falls back to its local ledger, so watch the Refiner logs for `billing token event failed`.

## Interoperability contract

For the split platform to stay coherent:

- Refiner should proxy `/billing`, `/billing/admin`, `/billing/assets/*`, `/api/billing/dashboard/customer`, and `/api/billing/dashboard/admin` to Billing
- Refiner should proxy user token routes to Billing
- Refiner should call Billing internal routes with its own Customers-issued service-account token
- Billing should resolve session and password truth from Customers
- Billing should record final account events into nmchain

See also:

- [Infrastructure budget and provider-cost hold contract](docs/INFRASTRUCTURE_BUDGETS.md)
- `${NM_LOCAL_REPO_ROOT}/rag_demo/SERVICE_SPLIT_ARCHITECTURE.md`
