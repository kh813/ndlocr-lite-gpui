#!/usr/bin/env bash
set -euo pipefail

# Run all regression tests (Rust frontend + Python bridge).
# Set NDLOCR_RUN_MODEL_TESTS=1 to include full ONNX model inference E2E tests.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "==> Running Rust tests (gpui-frontend)"
cargo test --manifest-path "${REPO_ROOT}/gpui-frontend/Cargo.toml"

if [ -x "${REPO_ROOT}/venv/bin/python" ]; then
  echo "==> Running Python tests (py-bridge)"
  "${REPO_ROOT}/venv/bin/python" -m unittest discover -s "${REPO_ROOT}/py-bridge/tests" -v
else
  echo "Warning: ${REPO_ROOT}/venv/bin/python not found; skipping Python tests." >&2
  exit 1
fi

echo "==> All tests passed!"
