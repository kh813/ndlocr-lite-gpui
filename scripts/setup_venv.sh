#!/usr/bin/env bash
set -euo pipefail

# Build a flet-free Python 3.12 venv alongside the GPUI app.
# Usage:
#   ./scripts/setup_venv.sh [UPSTREAM_SOURCE] [VENV_DIR]
# Examples:
#   ./scripts/setup_venv.sh ../ndlocr-lite ./venv
#   ./scripts/setup_venv.sh ndlocr-lite ./venv

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

UPSTREAM_SOURCE="${1:-${REPO_ROOT}/../ndlocr-lite}"
VENV_DIR="${2:-${REPO_ROOT}/venv}"
PYTHON_VERSION="${NDLOCR_PYTHON_VERSION:-3.12}"

if ! command -v uv >/dev/null 2>&1; then
  echo "Error: 'uv' is required. Install uv first (e.g. brew install uv)." >&2
  exit 1
fi

echo "==> Creating venv at ${VENV_DIR} (Python ${PYTHON_VERSION})"
uv venv --python "${PYTHON_VERSION}" --clear "${VENV_DIR}"

TMP_REQ="$(mktemp)"
trap 'rm -f "${TMP_REQ}"' EXIT

if [ -d "${UPSTREAM_SOURCE}" ] && [ -f "${UPSTREAM_SOURCE}/requirements.txt" ]; then
  echo "==> Extracting non-flet requirements from ${UPSTREAM_SOURCE}/requirements.txt"
  # Exclude flet and relax the darwin-only onnxruntime==1.23.2 pin so TableCenterNet (DeformConv) works on macOS.
  grep -Ev '^[[:space:]]*(#|$|flet(\[|==|>=|<=|~=|!=|<|>|[[:space:]]|$))' "${UPSTREAM_SOURCE}/requirements.txt" \
    | sed -E 's/and sys_platform != "darwin"//g; /or sys_platform == "darwin"/d' > "${TMP_REQ}"
  echo "==> Installing non-flet dependencies"
  uv pip install --python "${VENV_DIR}/bin/python" -r "${TMP_REQ}"
  echo "==> Installing upstream ndlocr-lite (--no-deps) from ${UPSTREAM_SOURCE}"
  uv pip install --python "${VENV_DIR}/bin/python" --no-deps "${UPSTREAM_SOURCE}"
else
  echo "==> Resolving non-flet dependencies for PyPI package: ${UPSTREAM_SOURCE}"
  # Install package without deps, then install metadata requires excluding flet.
  uv pip install --python "${VENV_DIR}/bin/python" --no-deps "${UPSTREAM_SOURCE}"
  "${VENV_DIR}/bin/python" - <<'PY' > "${TMP_REQ}"
from importlib.metadata import requires

for req in requires("ndlocr-lite") or []:
    name = req.split(";")[0].strip().lower()
    if name.startswith("flet"):
        continue
    if 'or sys_platform == "darwin"' in req or "or sys_platform == 'darwin'" in req:
        continue
    req = req.replace(' and sys_platform != "darwin"', "").replace(" and sys_platform != 'darwin'", "")
    print(req)
PY
  echo "==> Installing resolved non-flet dependencies"
  uv pip install --python "${VENV_DIR}/bin/python" -r "${TMP_REQ}"
fi

if [ -d "${REPO_ROOT}/py-bridge" ]; then
  echo "==> Installing py-bridge (--no-deps)"
  uv pip install --python "${VENV_DIR}/bin/python" --no-deps -e "${REPO_ROOT}/py-bridge"
fi

echo "==> Done. Python executable: ${VENV_DIR}/bin/python"
"${VENV_DIR}/bin/python" --version
