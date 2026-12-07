#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
if [ "$(id -u)" -eq 0 ]; then echo "Run as runtime user, not root." >&2; exit 1; fi
python3 -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ required"'
python3 -m venv .venv
.venv/bin/python -m pip install -e .
cfg="$HOME/.config/ssh-hub-manager"
install -d -m 700 "$cfg" "$HOME/.ssh/ssh-hub-manager"
if [ ! -e "$cfg/config.toml" ]; then install -m 600 config/ssh-hub.example.toml "$cfg/config.toml"; fi
if [ ! -e "$cfg/authorized_keys" ]; then install -m 600 /dev/null "$cfg/authorized_keys"; fi
.venv/bin/ssh-hub --config "$cfg/config.toml" config-check
echo "Configure targets, keys and trust files before deploying."
