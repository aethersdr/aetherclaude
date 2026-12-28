#!/usr/bin/env bash
# The host's secrets: encrypted on disk with a key only this machine's TPM can
# open, decrypted once per boot into memory for the services to load. As root:
#
#   ac-secrets.sh load        decrypt everything (ac-secrets.service)
#   ac-secrets.sh set NAME    store standard input as NAME, for the next start
#                             of the services that use it
#
# Not decrypted per service start: the TPM serves one request at a time, and
# the GitHub service starts once per request.
set -euo pipefail
STORE=${AC_SECRETS_STORE:-/etc/aetherclaude/secrets}
OPEN=${AC_SECRETS_OPEN:-/run/ac-secrets}
umask 077

open_one() {
    systemd-creds decrypt --name="$1" "$2" - > "$OPEN/.$1.new" && [ -s "$OPEN/.$1.new" ] && mv "$OPEN/.$1.new" "$OPEN/$1" && return
    rm -f "$OPEN/.$1.new"
    echo "ac-secrets: cannot decrypt $1" >&2
    return 1
}

case "${1:-}" in
    load)
        failed=0
        for file in "$STORE"/*.cred; do
            name=${file##*/}
            open_one "${name%.cred}" "$file" || failed=1
        done
        exit $failed ;;
    set)
        name=${2:-}
        [[ $name =~ ^[a-z][a-z0-9.-]*$ ]] || { echo 'ac-secrets: bad name' >&2; exit 2; }
        mkdir -p -m 700 "$STORE" "$OPEN"
        new=$STORE/.$name.new
        trap 'rm -f "$new"' EXIT
        systemd-creds encrypt --with-key=host+tpm2 --tpm2-pcrs= --name="$name" - - > "$new"
        # Replace the old one only by a file that opens again.
        open_one "$name" "$new"
        sync "$new"
        mv "$new" "$STORE/$name.cred" ;;
    *) echo 'usage: ac-secrets.sh load | set NAME' >&2; exit 2 ;;
esac
