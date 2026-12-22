#!/usr/bin/env bash
# Avvia il gateway LAN Televideo RAI usato dall'ESP32/C64 (c64esp32cart).
# Uso: tools/televideo_server.sh [porta]     (default 8080, oppure variabile PORT)
set -euo pipefail

cd "$(dirname "$0")"

PORT="${1:-${PORT:-8080}}"
PYTHON="${PYTHON:-python3}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Errore: $PYTHON non trovato" >&2
  exit 1
fi

echo "Avvio Televideo gateway sulla porta $PORT (Ctrl+C per fermare)..."
exec "$PYTHON" televideo_server.py --port "$PORT"
