#!/usr/bin/env bash
# Give the orchestrator an account of its own, or take it back.
# See config/orchestrator-account/README.md. Run as root on the Linux host.
#
#   orchestrator-account.sh on      wait for a gap between runs, then switch; undone if a check fails
#   orchestrator-account.sh off     the same, back to one account
#   orchestrator-account.sh check   check the current state against "on"
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo 'run as root' >&2; exit 2; }
repo=$(dirname "$(dirname "$(realpath "${BASH_SOURCE[0]}")")")
src=$repo/config/orchestrator-account
etc=${AC_ETC:-/etc}
units=$etc/systemd/system
name=50-orchestrator-account.conf
agent=aetherclaude account=acorch
folders=(/srv/aetherclaude/state /srv/aetherclaude/workspace /srv/aetherclaude/worktrees /srv/aetherclaude/checks/in)
jobs=('ac-run@*' 'ac-claude@*' 'ac-task@*' 'ac-pr-check@*' 'ac-review-post@*' ac-break-finder.service ac-dc-rotate.service ac-deploy.service)
WAIT=${WAIT:-3600}

say() { echo "$(date +%T) $*"; }
running() { systemctl list-units "${jobs[@]}" --state=active,activating,deactivating,reloading --no-legend --plain | awk '{print $1}'; }
settings() { grep -v '^#' "$src/units"; }

pause() {
    local end=$((SECONDS + WAIT))
    timers=$(systemctl list-units 'ac-*.timer' --state=active --no-legend --plain | awk '{print $1}')
    while true; do
        while [ -n "$(running)" ]; do
            [ $SECONDS -lt $end ] || { say "still running: $(running | tr '\n' ' ')"; return 1; }
            sleep 2
        done
        systemctl stop ac-dispatch.socket $timers
        [ -n "$(running)" ] || break
        systemctl start ac-dispatch.socket $timers
    done
    say 'paused'
    systemctl stop ac-claude.socket ac-github-control.socket ac-dashboard.service ac-dashboard-files.service ac-dc-gateway.service
}

# The next functions run inside "if" and "||", where set -e has no effect: each
# step says itself that it failed.
resume() {
    systemctl daemon-reload || return 1
    systemctl start ac-dashboard-files.service ac-dc-gateway.service ac-github-control.socket ac-claude.socket ac-dispatch.socket ac-dashboard.service || return 1
    systemctl restart ac-proc-bridge.service || return 1
    systemctl start $timers || return 1
    say 'running again'
}

own() {  # own FROM TO
    chown -Rh --from="$1:$1" "$2:$2" "${folders[@]}"
}

put_on() {
    install -D -m 644 "$src/acorch.sysusers" "$etc/sysusers.d/acorch.conf" || return 1
    systemd-sysusers "$etc/sysusers.d/acorch.conf" || return 1
    [ "$(id -u "$account")" = "$(awk '{print $3}' "$src/acorch.sysusers")" ] || { say "$account has another number"; return 1; }
    own "$agent" "$account" || return 1
    # Claude's service mounts the checkout inside this folder and has to get to it.
    chmod 711 /srv/aetherclaude/workspace || return 1
    install -m 644 "$src/ac-orchestrator-files.service" "$units/" || return 1
    while read -r unit file; do
        install -D -m 644 "$src/$file" "$units/$unit.d/$name" || return 1
    done < <(settings)
}

take_off() {
    settings | while read -r unit _; do
        rm -f "$units/$unit.d/$name"
        rmdir --ignore-fail-on-non-empty "$units/$unit.d" 2>/dev/null || true
    done
    systemctl stop ac-orchestrator-files.service 2>/dev/null || true
    rm -f "$units/ac-orchestrator-files.service"
    ! id -u "$account" >/dev/null 2>&1 || own "$account" "$agent"
}

as_agent() { systemd-run -q --wait --pipe --collect -p User="$agent" -p PrivateTmp=yes "$@" < /dev/null; }

check() {
    local bad=0 other
    no() { say "NOT OK: $*"; bad=1; }
    for unit in ac-run@x ac-pr-check@x ac-break-finder ac-task@contributors ac-task@batch-triage ac-task@eval; do
        [ "$(systemctl show "$unit.service" -p User --value)" = "$account" ] || no "$unit does not run as $account"
    done
    for unit in ac-claude@x ac-task@antares-sweep ac-task@cpp-aibom ac-task@agent-sbom ac-dc-gateway; do
        [ "$(systemctl show "$unit.service" -p User --value)" = "$agent" ] || no "$unit does not run as $agent"
    done
    other=$(find "${folders[@]}" ! -user "$account" -print -quit)
    [ -z "$other" ] || no "$other is not owned by $account"
    for socket in ac-github-control ac-dispatch ac-claude; do
        as_agent python3 -c "import socket; socket.socket(socket.AF_UNIX).connect('/run/$socket.sock')" 2>/dev/null \
            && no "$agent can reach $socket"
    done
    as_agent python3 -c "import socket; socket.socket(socket.AF_UNIX).connect('/run/ac-github.sock')" || no "$agent cannot reach the GitHub tools"
    for folder in "${folders[@]}"; do
        as_agent test -w "$folder" && no "$agent can write $folder"
    done
    # As Claude's service sees it (claude.conf).
    as_agent -p BindReadOnlyPaths=/run/ac-orchestrator/agent-workspace:/srv/aetherclaude/workspace/AetherSDR \
        test -r /srv/aetherclaude/workspace/AetherSDR/.git/HEAD || no "Claude's service cannot read the checkout"
    for unit in ac-dashboard-files.service ac-orchestrator-files.service ac-dc-gateway.service ac-dashboard.service \
                ac-github-control.socket ac-dispatch.socket ac-claude.socket; do
        systemctl is-active -q "$unit" || no "$unit is not active"
    done
    [ "$bad" = 1 ] || say 'all checks passed'
    return "$bad"
}

case "${1:-}" in
    on)
        pause || exit 1
        if put_on && resume && sleep 5 && check; then
            say "the orchestrator runs as $account"
        else
            say 'undoing'
            systemctl stop ac-dispatch.socket ac-claude.socket ac-github-control.socket ac-dashboard.service ac-dashboard-files.service ac-dc-gateway.service $timers || true
            take_off && resume || say 'UNDO FAILED: look at the messages above'
            exit 1
        fi ;;
    off)
        pause || exit 1
        take_off && resume || { say 'FAILED: look at the messages above'; exit 1; }
        say "the orchestrator runs as $agent" ;;
    check) check ;;
    *) sed -n '2,8s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
