#!/usr/bin/env bash
# Writes the exact package versions, with hashes, that the image and CI install:
#   requirements.txt        what the service needs at run time
#   requirements-dev.txt    the same, and what the tests need
#   requirements-build.txt  pip and the tools that build our own package
#
#   scripts/update-pins.sh          the newest versions pyproject.toml allows, and the newest base image
#   scripts/update-pins.sh --keep   keep versions that still fit; use it after a change to pyproject.toml
#   scripts/update-pins.sh --check  write nothing; fail if the files do not fit pyproject.toml (CI)
#
# Every version must have a ready-made wheel for amd64 and for arm64.
# Commit the result on a branch and open a pull request: CI tests it like any other change.
set -euo pipefail
cd "$(dirname "$0")/.."
mode="${1:-}"
upgrade=()
case "$mode" in
  '') upgrade=(--upgrade) ;;
  --keep | --check) ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
python3 -m venv "$work/venv"
"$work/venv/bin/python" -m pip install --quiet --disable-pip-version-check \
  --require-hashes --only-binary=:all: -r scripts/uv-requirements.txt
python3 - > "$work/build.in" <<'PY'
import tomllib

with open("pyproject.toml", "rb") as project:
    print("pip", *tomllib.load(project)["build-system"]["requires"], sep="\n")
PY

pin() { # <file> <input for uv>...
  local file="$1" arch
  shift
  for arch in x86_64 aarch64; do
    rm -f "$work/$arch.txt"
    [ ! -f "$file" ] || cp "$file" "$work/$arch.txt"
    "$work/venv/bin/uv" pip compile --quiet --no-header --no-annotate --generate-hashes "${upgrade[@]}" \
      --python-version 3.13 --python-platform "$arch-manylinux_2_28" --only-binary :all: \
      "$@" --output-file "$work/$arch.txt"
    sed -i '1i # Written by scripts/update-pins.sh. Do not edit.' "$work/$arch.txt"
  done
  if ! diff "$work/x86_64.txt" "$work/aarch64.txt"; then
    echo "$file: amd64 and arm64 would get different packages" >&2
    exit 1
  fi
  if [ "$mode" != --check ]; then
    cp "$work/x86_64.txt" "$file"
  elif ! diff "$file" "$work/x86_64.txt"; then
    echo "$file does not fit pyproject.toml. Run scripts/update-pins.sh --keep and commit the result." >&2
    exit 1
  fi
}

pin requirements.txt pyproject.toml
pin requirements-dev.txt pyproject.toml --extra dev --constraint requirements.txt
pin requirements-build.txt "$work/build.in" --constraint requirements-dev.txt

if [ -z "$mode" ]; then
  digest="$(python3 - <<'PY'
import json
import urllib.request

with urllib.request.urlopen(
    "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull", timeout=30
) as reply:
    token = json.load(reply)["token"]
request = urllib.request.Request(
    "https://registry-1.docker.io/v2/library/python/manifests/3.13-slim",
    method="HEAD",
    headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.oci.image.index.v1+json"},
)
with urllib.request.urlopen(request, timeout=30) as reply:
    print(reply.headers["Docker-Content-Digest"])
PY
  )"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "no digest for the base image: $digest" >&2; exit 1; }
  sed -i -E "s#^FROM python:3\.13-slim(@sha256:[0-9a-f]+)?#FROM python:3.13-slim@$digest#" Containerfile
fi
if grep '^FROM ' Containerfile | grep -qvE '^FROM python:3\.13-slim@sha256:[0-9a-f]{64}( |$)'; then
  echo "Containerfile: every FROM line needs the digest of the base image" >&2
  exit 1
fi
