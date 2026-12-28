#!/usr/bin/env bash
# The folders of one account as the other sees them, once the orchestrator runs
# as acorch (config/orchestrator-account). A view maps the owner to the account
# that uses it; on disk nothing changes. Links in a view are not followed.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/ac-host.sh"

views=${AC_ORCHESTRATOR_VIEWS:-/run/ac-orchestrator}
account=${AC_ORCHESTRATOR_ACCOUNT:-acorch}

down() {
    findmnt -rno TARGET | awk -v v="$views/" 'index($0, v) == 1' | sort -r | while read -r target; do umount "$target"; done
}

view() {  # view NAME SOURCE rw|ro OWNER USER
    mkdir -p "$views/$1"
    mount --bind -o "X-mount.idmap=u:$(id -u "$4"):$(id -u "$5"):1 g:$(id -g "$4"):$(id -g "$5"):1,nosymfollow,$3" "$2" "$views/$1"
}

down
[ "${1:-up}" = up ] || exit 0
claude=$AC_HOME/.connector-state/.claude
view data "$AC_DATA" rw aetherclaude "$account"
view logs "$AC_LOGS" rw aetherclaude "$account"
view run "$AC_RUN" rw aetherclaude "$account"
view projects "$claude/projects" rw aetherclaude "$account"
view codeguard "$claude/plugins/marketplaces/project-codeguard" ro aetherclaude "$account"
view graph "$AC_GRAPH" ro aetherclaude "$account"
view agent-workspace "$AC_WORKSPACE" ro "$account" aetherclaude
view agent-worktrees "$AC_WORKTREES" ro "$account" aetherclaude
