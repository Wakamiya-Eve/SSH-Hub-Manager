#!/usr/bin/env bash
# One-time migration of the standard managed dtach installation. Run via admin SSH.
set -euo pipefail
umask 077
export LC_ALL=C
[[ $EUID == 0 ]] || { echo 'Run as root via separate administrative SSH.' >&2; exit 1; }
cd /opt/SSH-Hub-Manager
py=$PWD/.venv/bin/python
cfg=/home/ssh-hub/.config/ssh-hub-manager/config.toml
key=/home/ssh-hub/.ssh/ssh-hub-manager/hub_host_ed25519
dashboard=ssh-hub-dashboard.service
unit=ssh-hub-gateway.service
file=/etc/systemd/system/$unit
pattern='ssh-hub-channel-gateway-dtach@*.service'
state=/root/ssh-hub-sh17-gateway
exec 9>/run/lock/ssh-hub-sh17-gateway.lock
flock -n 9
hub() { runuser -u ssh-hub -- "$py" -m ssh_hub_manager --config "$cfg" "$@"; }
fail() { echo "$*" >&2; exit 1; }
list_old() {
    systemctl list-units --all --type=service --plain --no-legend --no-pager "$pattern" |
        awk '$3=="active" || $3=="activating" || $3=="reloading" {print $1}'
}
check() {
    hub config-check
    hub deploy-check
    hub backend-ready
    systemctl is-active --quiet "$dashboard"
    [[ $(systemctl show -p User --value "$dashboard") == ssh-hub ]]
    runuser -u ssh-hub -- "$py" - "$cfg" "$key" <<'PY'
from pathlib import Path
import sys
from ssh_hub_manager.config import load_config
from ssh_hub_manager.gateway.channel_gateway import check_gateway
config = load_config(sys.argv[1])
if config.session_backend.kind != "dtach":
    sys.exit("Expected managed dtach")
for name, item in config.sessions.items():
    if item.listen_port and item.enabled and config.targets[item.target].enabled:
        check_gateway(config, name, Path(sys.argv[2]))
        print("Will listen:", name, item.listen_port, config.hub.listen_hosts or (config.hub.listen_host,))
PY
    echo 'Current per-template services:'
    list_old
    hub session-list
}
rollback() {
    [[ -f $state/ready ]] || fail "No migration record at $state"
    if [[ -e $file ]]; then
        cmp -s "$file" "$state/bundle/$unit" || fail 'Unit changed. Inspect before rollback.'
        systemctl disable --now "$unit"
        mv "$file" "$state/removed.service"
        systemctl daemon-reload
    fi
    while read -r old; do systemctl enable "$old"; done < "$state/enabled"
    while read -r old; do systemctl start "$old"; done < "$state/active"
    systemctl restart "$dashboard"
    mv -T "$state" "$state.rollback.$(date +%s)"
    echo 'Restored prior service layout. Configuration and TLS files were not replaced.'
}
healthy() {
    systemctl is-active --quiet "$unit" && hub gateway-status &&
        systemctl is-active --quiet "$dashboard" &&
        curl -q --noproxy '*' --cacert /etc/ssh-hub-manager/tls-sh17-lan/ca.crt \
          --max-time 3 -fsS -o /dev/null https://127.0.0.1:8780/
}
migrate() {
    check
    [[ ! -e $state && ! -e $file && ! -L $file ]] || fail 'Existing migration or unit. Use status.'
    [[ $(systemctl show -p LoadState --value "$unit") == not-found ]] || fail 'Unit already exists.'
    work=$(mktemp -d /root/ssh-hub-sh17-stage.XXXXXXXX)
    echo "Staging: $work"
    "$py" -m ssh_hub_manager --config "$cfg" deploy-render --user ssh-hub --host-key "$key" --output "$work/bundle"
    systemd-analyze verify "$work/bundle/$unit"
    list_old > "$work/active"
    systemctl list-unit-files --type=service --no-legend --no-pager "$pattern" |
        awk '$2=="enabled" {print $1} $2=="enabled-runtime" {exit 1}' > "$work/enabled"
    # Some systemd versions list just the template, even for enabled instances.
    for link in /etc/systemd/system/*.wants/ssh-hub-channel-gateway-dtach@*.service; do
        [[ -L $link ]] || continue
        basename "$link" >> "$work/enabled"
    done
    for link in /run/systemd/system/*.wants/ssh-hub-channel-gateway-dtach@*.service; do
        [[ ! -L $link ]] || fail "Review runtime enablement before switching: $link"
    done
    sort -u -o "$work/enabled" "$work/enabled"
    cat "$work/active" "$work/enabled" | sort -u > "$work/all"
    while read -r old; do
        [[ $old =~ ^ssh-hub-channel-gateway-dtach@[A-Za-z0-9_-]+\.service$ ]] || fail "Unexpected unit $old"
        cmd=$(systemctl show -p ExecStart --value "$old")
        [[ $(systemctl show -p User --value "$old") == ssh-hub && $cmd == *"$cfg"* && $cmd == *"$key"* ]] ||
            fail "Check runtime paths for $old"
    done < "$work/all"
    cp "$cfg" "$work/before.toml"
    touch "$work/ready"
    mv -T "$work" "$state"
    trap 'rc=$?; trap - EXIT; echo "Switch failed. Restoring services." >&2; rollback; exit "$rc"' EXIT
    systemctl stop "$dashboard"
    cmp -s "$cfg" "$state/before.toml"
    list_old > "$state/now"
    cmp -s "$state/now" "$state/active"
    while read -r old; do systemctl stop "$old"; done < "$state/active"
    while read -r old; do systemctl disable "$old"; done < "$state/enabled"
    install -m 0644 "$state/bundle/$unit" "$file"
    systemctl daemon-reload
    [[ -z $(list_old) ]] || fail 'Old listeners still active'
    systemctl enable --now "$unit"
    for attempt in {1..15}; do
        if hub gateway-status; then break; fi
        sleep 1
    done
    hub gateway-status
    systemctl start "$dashboard"
    for attempt in {1..10}; do
        if healthy; then
            trap - EXIT
            echo "Switch complete. Recovery record: $state"
            return
        fi
        sleep 1
    done
    fail 'Health check failed'
}
case "${1:-}" in
    check) check ;;
    migrate) migrate ;;
    status) healthy; list_old ;;
    rollback) rollback ;;
    *) fail 'Usage: bash scripts/sh17-gateway.sh check|migrate|status|rollback' ;;
esac
