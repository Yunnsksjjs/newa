#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# *exec replaces the shell so systemd signals uvicorn directly, not bash*
exec /root/venv/bin/python3 -u shopify.py
