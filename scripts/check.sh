#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--preflight" ]; }; then
    echo "Usage: check.sh [--preflight]" >&2; exit 2
fi
hub=".venv/bin/ssh-hub"
cfg="$HOME/.config/ssh-hub-manager/config.toml"
"$hub" --config "$cfg" config-check
"$hub" --config "$cfg" env-check
"$hub" --config "$cfg" deploy-check
"$hub" --config "$cfg" targets
if [ "${1:-}" = "--preflight" ]; then "$hub" --config "$cfg" preflight; fi
