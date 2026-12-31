#!/usr/bin/env bash
set -euo pipefail

# Always run from the repository root directory where this script lives
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export PYTHONUTF8=1

echo "============================================================"
echo "  SONGNAT CRM - KHOI TAO TAI KHOAN ADMIN CHINH (RFP SEC 01)"
echo "============================================================"
echo ""

# Auto-detect Python (venv -> .venv -> python3 -> python)
PY_CMD=""
if [ -x "$SCRIPT_DIR/venv/bin/python" ]; then
    PY_CMD="$SCRIPT_DIR/venv/bin/python"
elif [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    PY_CMD="$SCRIPT_DIR/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PY_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PY_CMD="python"
else
    echo "[LOI] Khong tim thay Python 3.12+ tren may nay."
    echo "Hay cai dat Python 3 va chay: pip install -r requirements.txt"
    exit 1
fi

echo "[1/2] Dang cap nhat co so du lieu (alembic upgrade head)..."
"$PY_CMD" -m alembic upgrade head

echo ""
echo "[2/2] Khoi chay trinh tao tai khoan Admin Chinh..."
echo ""
"$PY_CMD" scripts/create_platform_admin.py
