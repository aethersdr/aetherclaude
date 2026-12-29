#!/usr/bin/env bash
# Sign Claude in on the Linux host, or show the current sign-in. Run as root in a terminal.
#
#   claude-sign-in.sh          sign in; opens a link to approve in a browser
#   claude-sign-in.sh status   show whether and until when Claude is signed in
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo 'run as root' >&2; exit 2; }
[ "${1:-login}" = status ] && what=status || what=login
# With an empty home, so that nothing but the sign-in is written.
exec systemd-run --quiet --wait --pty --collect -p User=aetherclaude -p Group=aetherclaude -p UMask=0077 \
    -p PrivateTmp=yes -p ProtectSystem=strict -p ReadWritePaths=/var/lib/ac-sign-in \
    -p TemporaryFileSystem=/home/aetherclaude:mode=0700,uid=965,gid=965 \
    -E HOME=/home/aetherclaude -E CLAUDE_SECURESTORAGE_CONFIG_DIR=/var/lib/ac-sign-in \
    -E HTTPS_PROXY=http://127.0.0.1:8888 -E HTTP_PROXY=http://127.0.0.1:8888 \
    /usr/local/bin/claude auth "$what"
