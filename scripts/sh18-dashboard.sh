#!/usr/bin/env bash
# Update only the standard SH17 Dashboard. Keep the unified Gateway and its clients running.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run as root.' >&2; exit 1; }
cd /opt/SSH-Hub-Manager
unit=ssh-hub-dashboard.service
gateway=ssh-hub-gateway.service
dir=/etc/systemd/system/$unit.d
drop=$dir/30-sh18-enrollment.conf
envfile=/etc/ssh-hub-manager/dashboard.env
networks=192.168.0.0/24,192.168.7.0/24,10.144.144.0/24
ca=/etc/ssh-hub-manager/tls-sh17-lan/ca.crt
py=$PWD/.venv/bin/python
fail() { echo "$*" >&2; exit 1; }
pid() { systemctl show "$gateway" -p MainPID --value; }
policy() { printf '[Service]\nEnvironment=SSH_HUB_ENROLLMENT_NETWORKS=%s\n' "$networks"; }
check() {
    [[ $(systemctl show "$unit" -p User --value) == ssh-hub ]] || fail 'Unexpected Dashboard user'
    [[ -r $envfile && -r $ca ]] || fail 'Missing SH17 Dashboard environment or CA'
    if grep -Eq '^[[:space:]]*SSH_HUB_ENROLLMENT_NETWORKS[[:space:]]*=' "$envfile"; then
        fail 'Existing enrollment policy in dashboard.env. Review it before deploying.'
    fi
    if [[ -L $dir || -L $drop ]] || { [[ -e $drop ]] && ! policy | cmp -s - "$drop"; }; then
        fail 'Refusing to replace a custom enrollment policy or symlink'
    fi
    bash scripts/sh17-gateway.sh status
    runuser -u ssh-hub -- "$py" - "$1" <<'PY'
from pathlib import Path
import sys
from ssh_hub_manager import config_store
from ssh_hub_manager.dashboard import app
from ssh_hub_manager.key_store import KeyStore
from ssh_hub_manager.transport import validate_known_hosts_file

home = Path("/home/ssh-hub")
if Path.home() != home or Path(app.__file__).resolve().parent != Path.cwd() / "src/ssh_hub_manager/dashboard":
    sys.exit("Expected standard ssh-hub HOME and editable installation")
path = home / ".config/ssh-hub-manager/config.toml"
snapshot = config_store.read(path)
config_store.check_write(path, snapshot.revision)
validate_known_hosts_file(snapshot.config.known_hosts_file)
if not (app._STATIC / "enrollment.mjs").is_file():
    sys.exit("Missing SH18 Dashboard assets")
store = KeyStore()
if sys.argv[1] == "deploy":
    store.initialize()
store.list_keys()
print("Dashboard code and configuration OK")
PY
}
ready() {
    systemctl is-active --quiet "$unit" &&
        systemctl is-active --quiet "$gateway" &&
        systemctl show "$unit" -p Environment --value | grep -Fq "SSH_HUB_ENROLLMENT_NETWORKS=$networks" &&
        curl -q --noproxy '*' -fsS --max-time 3 --cacert "$ca" -o /dev/null \
          https://127.0.0.1:8780/static/enrollment.mjs
}
case "${1:-}" in
    check) check check ;;
    deploy)
        exec 9>/run/lock/ssh-hub-sh18-dashboard.lock
        flock -n 9
        before=$(pid)
        check deploy
        if [[ ! -e $drop ]]; then
            mkdir -p "$dir"
            tmp=$(mktemp "$dir/.sh18.XXXXXX")
            trap 'rm -f "$tmp"' EXIT
            policy > "$tmp"
            chmod 644 "$tmp"
            ln "$tmp" "$drop"
        fi
        systemctl daemon-reload
        systemctl restart "$unit"
        for attempt in {1..15}; do
            if ready 2>/dev/null; then break; fi
            sleep 1
        done
        ready || fail 'Dashboard HTTPS check failed. Inspect ssh-hub-dashboard.service.'
        [[ $(pid) == "$before" ]] || fail 'Gateway PID changed. Inspect Gateway status.'
        echo "Dashboard HTTPS OK. Gateway PID unchanged ($before)."
        ;;
    status)
        ready || fail 'Check SH18 policy, Dashboard and HTTPS.'
        bash scripts/sh17-gateway.sh status
        echo "Dashboard HTTPS OK. Gateway PID $(pid)."
        ;;
    *) fail 'Usage: bash scripts/sh18-dashboard.sh check|deploy|status' ;;
esac
