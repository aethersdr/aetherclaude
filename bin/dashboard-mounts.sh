#!/usr/bin/env bash
# The agent's folders as the dashboard's account sees them.
#
# Each folder is mounted a second time with the agent's uid and gid mapped to
# acdash. On disk every file keeps the agent as its owner, whichever of the two
# wrote it. Links in these folders are not followed: the dashboard publishes
# some of the files, and the agent can write them. ac-dashboard.service binds these views to the usual paths and shows
# nothing else of the agent's home.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/ac-host.sh"

views=${AC_DASHBOARD_VIEWS:-/run/ac-dashboard}
account=${AC_DASHBOARD_ACCOUNT:-acdash}

down() {
    findmnt -rno TARGET | awk -v v="$views/" 'index($0, v) == 1' | sort -r | while read -r target; do umount "$target"; done
}

view() {  # view NAME SOURCE rw|ro
    if [ -d "$2" ]; then mkdir -p "$views/$1"; else touch "$views/$1"; fi
    mount --bind -o "X-mount.idmap=$map,nosymfollow,$3" "$2" "$views/$1"
}

down
[ "${1:-up}" = up ] || exit 0
map="u:$(id -u aetherclaude):$(id -u "$account"):1 g:$(id -g aetherclaude):$(id -g "$account"):1"
claude=$AC_HOME/.connector-state/.claude
install -d -m 700 -o aetherclaude -g aetherclaude "$claude/projects-archive"
view data "$AC_DATA" rw
view state "$AC_STATE" rw
view logs "$AC_LOGS" rw
view run "$AC_RUN" rw
view projects "$claude/projects" rw
view projects-archive "$claude/projects-archive" rw
view splunk "$AC_HOME/.splunk" rw
view settings.json "$claude/settings.json" ro
view defenseclaw "$AC_HOME/.connector-state/.defenseclaw" ro
view workspace "$AC_WORKSPACE" ro
view graph "$AC_GRAPH" rw
