ARG TARGET_PAGE_SIZE=4k
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

COPY pyproject.toml README.md requirements.txt requirements-build.txt ./
COPY billing_service ./billing_service

# pip and the build tools stay in /opt/build, so the final image does not have them.
RUN python -m venv /opt/build \
    && /opt/build/bin/pip install --require-hashes --only-binary=:all: -r requirements-build.txt \
    && python -m venv --without-pip /opt/venv \
    && /opt/build/bin/pip --python /opt/venv/bin/python install --require-hashes --only-binary=:all: -r requirements.txt \
    && /opt/build/bin/pip wheel --no-deps --no-build-isolation --wheel-dir /tmp/wheel . \
    && /opt/build/bin/pip --python /opt/venv/bin/python install --no-deps /tmp/wheel/*.whl \
    && /opt/build/bin/pip --python /opt/venv/bin/python check \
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

FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
ARG TARGET_PAGE_SIZE
LABEL org.opencontainers.image.page-size="${TARGET_PAGE_SIZE}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}"

# The service never installs packages, so the pip of the base image goes too.
RUN python -m pip uninstall --yes --quiet pip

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
