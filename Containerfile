ARG TARGET_PAGE_SIZE=4k
FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

COPY pyproject.toml README.md ./
COPY billing_service ./billing_service

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip setuptools wheel \
    && /opt/venv/bin/pip install . \
    && /opt/venv/bin/python - <<'PY'
import compileall
import pathlib
import shutil
import site

package_dir = pathlib.Path(site.getsitepackages()[0]) / "billing_service"
compileall.compile_dir(str(package_dir), force=True, quiet=1, legacy=True)
for path in package_dir.rglob("*.py"):
    path.unlink()
for cache_dir in sorted(package_dir.rglob("__pycache__"), reverse=True):
    shutil.rmtree(cache_dir)
PY

FROM python:3.13-slim
ARG TARGET_PAGE_SIZE
LABEL org.opencontainers.image.page-size="${TARGET_PAGE_SIZE}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}"

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

# Every image is a production build unless a developer explicitly passes
# --build-arg BILLING_BUILD_PROFILE=development. Billing refuses to start with
# BILLING_AUTH_OPEN or BILLING_DEV_MODE when this file says production (G9).
ARG BILLING_BUILD_PROFILE=production
RUN mkdir -p /etc/neuralmimicry \
    && printf '%s\n' "${BILLING_BUILD_PROFILE}" > /etc/neuralmimicry/billing-build-profile \
    && chmod 0444 /etc/neuralmimicry/billing-build-profile
LABEL io.neuralmimicry.billing.build-profile="${BILLING_BUILD_PROFILE}"

EXPOSE 5020
CMD ["python", "-m", "billing_service"]

# OCI metadata (final stage) so GHCR links the package to its source repository.
LABEL org.opencontainers.image.source="https://github.com/neuralmimicry/billing" \
      org.opencontainers.image.url="https://github.com/neuralmimicry/billing" \
      org.opencontainers.image.description="Token accounting, payment capture, and auditable ledger service for the NeuralMimicry platform" \
      org.opencontainers.image.vendor="NeuralMimicry"
