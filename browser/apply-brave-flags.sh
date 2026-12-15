#!/usr/bin/env bash
set -euo pipefail

# Generate Brave/Chromium flags for high-RTT media acceleration:
# - Dynamically base64-encodes a selective PAC script from rules.local.json
#   (falling back to rules.example.json)
# - Provisions a tmpfs browser cache under XDG_RUNTIME_DIR
# - Applies the Flatpak xdg-run/brave-cache:create override when installed
# - Writes GPU rasterization, zero-copy, cache, and PAC flags to brave-flags.conf

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

CONFIG_FILE=""
OUTPUT_FILE=""
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: apply-brave-flags.sh [--config PATH] [--output PATH] [--dry-run]

Options:
  --config PATH   Path to rules JSON (default: config/rules.local.json, else config/rules.example.json)
  --output PATH   Destination brave-flags.conf path (auto-detected if omitted)
  --dry-run       Print generated flags and planned actions without modifying files or Flatpak overrides
  -h, --help      Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config)
      [[ $# -ge 2 ]] || { echo "Error: --config requires a path" >&2; exit 1; }
      CONFIG_FILE="$2"
      shift 2
      ;;
    --output)
      [[ $# -ge 2 ]] || { echo "Error: --output requires a path" >&2; exit 1; }
      OUTPUT_FILE="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -z "${CONFIG_FILE}" ]]; then
  if [[ -f "${REPO_ROOT}/config/rules.local.json" ]]; then
    CONFIG_FILE="${REPO_ROOT}/config/rules.local.json"
  else
    CONFIG_FILE="${REPO_ROOT}/config/rules.example.json"
  fi
fi

if [[ ! -f "${CONFIG_FILE}" ]]; then
  echo "Error: config file not found: ${CONFIG_FILE}" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required to parse JSON and encode the PAC script" >&2
  exit 1
fi

# Dynamically construct and base64-encode the selective PAC script.
PAC_DATA_URL="$(
  python3 - "${CONFIG_FILE}" <<'PY'
import base64
import json
import sys

with open(sys.argv[1], "r", encoding="utf-8") as fh:
    cfg = json.load(fh)

port = int(cfg.get("proxy_port", 8080))
hosts = [str(h).strip().lower() for h in cfg.get("intercept_hosts", []) if str(h).strip()]

conditions = []
for pattern in hosts:
    if pattern.startswith("."):
        apex = pattern[1:]
        conditions.append(f'dnsDomainIs(h, {json.dumps(pattern)})')
        conditions.append(f'h === {json.dumps(apex)}')
    else:
        conditions.append(f'h === {json.dumps(pattern)}')

if conditions:
    cond_expr = " || ".join(conditions)
    pac_js = (
        "function FindProxyForURL(url, host) {\n"
        "  var h = (host || \"\").toLowerCase();\n"
        f"  if ({cond_expr}) {{\n"
        f"    return \"PROXY 127.0.0.1:{port}; DIRECT\";\n"
        "  }\n"
        "  return \"DIRECT\";\n"
        "}\n"
    )
else:
    pac_js = (
        "function FindProxyForURL(url, host) {\n"
        "  return \"DIRECT\";\n"
        "}\n"
    )

encoded = base64.b64encode(pac_js.encode("utf-8")).decode("ascii")
print(f"data:application/x-ns-proxy-autoconfig;base64,{encoded}")
PY
)"

RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
CACHE_DIR="${RUNTIME_DIR}/brave-cache"

IS_FLATPAK_BRAVE=0
if command -v flatpak >/dev/null 2>&1 && flatpak info com.brave.Browser >/dev/null 2>&1; then
  IS_FLATPAK_BRAVE=1
fi

if [[ -z "${OUTPUT_FILE}" ]]; then
  if [[ "${IS_FLATPAK_BRAVE}" -eq 1 ]]; then
    OUTPUT_FILE="${HOME}/.var/app/com.brave.Browser/config/brave-flags.conf"
  else
    OUTPUT_FILE="${XDG_CONFIG_HOME:-${HOME}/.config}/brave-flags.conf"
  fi
fi

FLAGS_CONTENT="$(cat <<EOF
--enable-gpu-rasterization
--enable-zero-copy
--force-gpu-mem-available-mb=2048
--disk-cache-size=2147483648
--disk-cache-dir=${CACHE_DIR}
--proxy-pac-url=${PAC_DATA_URL}
EOF
)"

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[dry-run] Config source: ${CONFIG_FILE}"
  echo "[dry-run] Would create tmpfs cache dir: ${CACHE_DIR}"
  if [[ "${IS_FLATPAK_BRAVE}" -eq 1 ]]; then
    echo "[dry-run] Would run: flatpak override --user --filesystem=xdg-run/brave-cache:create com.brave.Browser"
  fi
  echo "[dry-run] Would write flags to: ${OUTPUT_FILE}"
  printf '%s\n' "${FLAGS_CONTENT}"
  exit 0
fi

mkdir -p -- "${CACHE_DIR}"

if [[ "${IS_FLATPAK_BRAVE}" -eq 1 ]]; then
  flatpak override --user --filesystem=xdg-run/brave-cache:create com.brave.Browser
fi

mkdir -p -- "$(dirname -- "${OUTPUT_FILE}")"
printf '%s\n' "${FLAGS_CONTENT}" > "${OUTPUT_FILE}"

echo "Applied Brave flags from ${CONFIG_FILE}"
echo "  Cache dir : ${CACHE_DIR}"
echo "  Flags file: ${OUTPUT_FILE}"
if [[ "${IS_FLATPAK_BRAVE}" -eq 1 ]]; then
  echo "  Flatpak   : applied --filesystem=xdg-run/brave-cache:create override for com.brave.Browser"
fi
