#!/usr/bin/env bash
# Weekly rotation of DEFENSECLAW_GATEWAY_TOKEN.
#
# Why we don't use `defenseclaw setup rotate-token`: that command lives
# in the Python CLI which hasn't been published with 0.3.x release
# artifacts yet. So we do the equivalent manually: replace the token
# value in ~/.defenseclaw/.env (atomic 0o600 write) and restart the
# gateway sidecar, which is what the official command would do.
#
# Triggered by /Library/LaunchDaemons/com.aetherclaude.dc-rotate.plist
# weekly (Sunday 04:00). Manual invocation:
#   sudo -u aetherclaude /Users/Shared/aetherclaude/bin/run-defenseclaw-rotate.sh

set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/ac-host.sh"
export PATH="$AC_BIN:$AC_HOME/.local/bin:${TOOL_BASH%/*}:/usr/bin:/bin"
export HOME="$AC_HOME"
umask 077
if [[ ${1:-} == --dry-run ]]; then
    tmpdir=$(mktemp -d)
    trap 'rm -rf "$tmpdir"' EXIT
    mkdir "$tmpdir/.defenseclaw"
    printf 'PRESERVE=1\nDEFENSECLAW_GATEWAY_TOKEN=old\n' > "$tmpdir/.defenseclaw/.env"
    HOME=$tmpdir
elif [[ $# != 0 ]]; then
    exit 2
elif [[ $OSTYPE == linux* && ${INVOCATION_ID:-} == "" ]]; then
    echo 'Use ac-dc-rotate.service, which also restarts the gateway' >&2
    exit 2
fi
ENV_FILE="$HOME/.defenseclaw/.env"
LOG="$AC_LOGS/orchestrator.log"
if [[ ${1:-} == --dry-run ]]; then LOG=$tmpdir/test.log; fi
[[ -f $ENV_FILE && -r $ENV_FILE && ! -L $ENV_FILE && -w ${ENV_FILE%/*} ]] || { echo "Cannot safely rotate $ENV_FILE" >&2; exit 1; }

mkdir -p "$(dirname "$LOG")"
ts() { date "+%Y-%m-%dT%H:%M:%S"; }
log() { echo "$(ts) $1" >> "$LOG"; }

# 1. Generate a new token
NEW_GATEWAY_TOKEN=$(openssl rand -hex 32)

# 2. Update DefenseClaw's .env
tmp=$(mktemp "$ENV_FILE.new.XXXXXX")
trap 'rm -rf "$tmp" ${tmpdir:+"$tmpdir"}' EXIT
{
    grep -vE '^DEFENSECLAW_(DASHBOARD_BEARER|GATEWAY_TOKEN)=' "$ENV_FILE" || true
    printf 'DEFENSECLAW_GATEWAY_TOKEN=%s\n' "$NEW_GATEWAY_TOKEN"
} > "$tmp"
mv "$tmp" "$ENV_FILE"
if [[ ${1:-} == --dry-run ]]; then
    grep -qx PRESERVE=1 "$ENV_FILE"
    [[ $(grep -c '^DEFENSECLAW_GATEWAY_TOKEN=' "$ENV_FILE") == 1 ]]
    grep -qE '^DEFENSECLAW_GATEWAY_TOKEN=[0-9a-f]{64}$' "$ENV_FILE"
    echo 'Synthetic rotation passed. Live files and services unchanged.'
    exit 0
fi
if [[ $OSTYPE == linux* ]]; then
    # systemd runs the restart as ExecStartPost.
    log "Token Rotated: gateway credential updated"
    exit 0
fi

# 4. Restart gateway via launchd so the new token takes effect.
# launchd runs the gateway in the foreground under com.aetherclaude.dc-gateway
# (KeepAlive); kickstart -k restarts it through launchd. Without a sudoers
# entry for that, stop the foreground gateway process (this user owns it) and
# KeepAlive respawns it, reading the new token from .env at startup. The match
# is the bare binary path, so `defenseclaw-gateway tui` sessions are left alone.
if ! /usr/bin/sudo -n /bin/launchctl kickstart -k system/com.aetherclaude.dc-gateway >/dev/null 2>&1; then
    /usr/bin/pkill -TERM -u "$(id -u)" -f '^/Users/aetherclaude/.local/bin/defenseclaw-gateway$' || true
    log "Token rotation: dc-gateway kickstart not permitted; stopped gateway for launchd restart"
fi
sleep 3

# 5. Log a single line the dashboard tailer will catch
TOKEN_PREFIX="${NEW_GATEWAY_TOKEN:0:8}"
log "Token Rotated: gateway prefix=${TOKEN_PREFIX}…"
