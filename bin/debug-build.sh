#!/usr/bin/env bash
# Build AetherSDR with debug and sanitizer flags and run every test. Started by
# ac-build.service (main, NAME=main) and ac-check@.service (a PR or an agent's
# fix); the units decide what it can reach. Source arrives as a tar on stdin.
#
#   /srv/build   scratch directory, emptied here
#   /srv/base    main's compiler cache and test results
#   /srv/out     receives result.json and the logs
#   /srv/cache   a PR's or fix's own compiler cache, kept between its builds
#   /srv/lock    one file per build that may run at the same time, and "first"
#   /srv/first   written by build_check.py: names of the builds that go first, and
#                NAME.near, the files of a fix that only needs what is near them
set -uo pipefail
NAME="$1"
BIN="$(cd "$(dirname "$0")" && pwd)"
JOBS=8   # tests at once, and compile jobs if the host's jobserver is missing
LANES=3
report() { python3 -I "$BIN/build_report.py" "$@"; }
say() { echo "[$(date +%T)] $*"; }

# What runs from the source gets 9>&-, so it cannot give the lane away.
# A build that goes first shares the lock "first" while it waits. The others need
# that lock alone to take a lane, so they stand back until it has one.
take_lane() {
    local n
    [ ! -w /srv/lock/first ] || exec 8>/srv/lock/first
    while :; do
        if [ -n "$(find "/srv/first/$NAME" -mmin -2 2>/dev/null)" ]; then
            flock -s 8 2>/dev/null
        elif [ -w /srv/lock/first ]; then
            flock -u 8
            flock -n 8 || { sleep 2; continue; }
        fi
        for n in $(seq "$LANES"); do
            exec 9>"/srv/lock/lane-$n"
            flock -n 9 && { exec 8>&-; return; }
        done
        [ -n "$(find "/srv/first/$NAME" -mmin -2 2>/dev/null)" ] || flock -u 8 2>/dev/null
        sleep 2
    done
}
take_lane
empty() { find "$1" -mindepth 1 -delete; }
empty /srv/build; empty /srv/out
trap 'empty /srv/build' EXIT
say "$NAME: building"
cd /srv/build && mkdir -p src tmp home run && chmod 700 run || exit 1
tar -x --no-same-owner -C src || { report "$NAME" error "The source could not be unpacked."; exit 1; }

# Debug keeps Qt's and the C library's assertions. The sanitizer flags match
# AetherSDR's own ASan + UBSan lane, so undefined behaviour fails the test.
# Without -O1 the signal-processing tests take three times as long.
SAN="-fsanitize=address,undefined"
export CFLAGS="$SAN -fno-sanitize-recover=undefined -fno-omit-frame-pointer -gz=zstd -O1"
export CXXFLAGS="$CFLAGS -D_GLIBCXX_ASSERTIONS" LDFLAGS="$SAN"
export TMPDIR=/srv/build/tmp HOME=/srv/build/home XDG_RUNTIME_DIR=/srv/build/run
# Main fills the shared cache and other builds only read it. What a PR or fix
# compiles is kept for its own next build, where no other change can reach it.
export CCACHE_DIR=/srv/build/ccache CCACHE_MAXSIZE=40G
case "$NAME" in pr-*|issue-*) export CCACHE_DIR=/srv/cache CCACHE_MAXSIZE=8G ;; esac
if [ "$NAME" = main ]; then
    export CCACHE_REMOTE_STORAGE="file:/srv/base/shared" CCACHE_REMOTE_ONLY=1
else
    export CCACHE_REMOTE_STORAGE="file:/srv/base/shared|read-only"
fi
ccache --zero-stats >/dev/null

# AetherSDR's Debug build asks for -g3. Reports need only functions and lines,
# and -g1 compiles in a third less time. It has to come after the project's flags.
RULES=()
for lang in C CXX; do
    RULES+=("-DCMAKE_${lang}_COMPILE_OBJECT=<CMAKE_${lang}_COMPILER> <DEFINES> <INCLUDES> <FLAGS> -g1 -o <OBJECT> -c <SOURCE>")
done
# lld links the thousand test programs much faster. A host without it keeps ld.
command -v ld.lld >/dev/null && RULES+=(-DCMAKE_LINKER_TYPE=LLD)
# cmake reads CMAKE_GENERATOR; the launchers must be arguments for the vendored
# sub-builds to see them too.
timeout 15m cmake -S src -B out -G Ninja -DCMAKE_BUILD_TYPE=Debug -DAETHER_SHARED_CORE=ON "${RULES[@]}" \
    -DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache >/srv/out/configure.log 2>&1 9>&- \
    || { report "$NAME" configure; exit 1; }
say "$NAME: configured"
# Ninja takes its job slots from the host's jobserver.
POOL=/run/ac-jobserver/fifo
if [ -p "$POOL" ]; then export MAKEFLAGS="-j --jobserver-auth=fifo:$POOL"; JOBARG=(); else JOBARG=(-j "$JOBS"); fi
# A fix with a NAME.near builds and runs only what belongs to its files.
ONLY="" TARGETS=() NEAR=()
if [ -f "/srv/first/$NAME.near" ]; then
    report "$NAME" near || { report "$NAME" error "The tests near the change could not be chosen."; exit 1; }
    ONLY=1 near="$(cat /srv/build/near.tests)"
    mapfile -t TARGETS </srv/build/near.targets
    NEAR=(-R "$near")
fi
if [ -z "$ONLY" ] || [ "${#TARGETS[@]}" -gt 0 ]; then
    timeout 90m cmake --build out -- "${JOBARG[@]}" -k 50 "${TARGETS[@]}" >/srv/out/build.log 2>&1 9>&- || { report "$NAME" build; exit 1; }
fi
say "$NAME: compiled; $(ccache --print-stats | awk '/^(direct|preprocessed)_cache_hit|^remote_storage_hit|^cache_miss/{printf "%s=%s ", $1, $2}')"

# Qt would write to the host's journal; its messages belong in the test output.
export QT_QPA_PLATFORM=offscreen QT_NO_GLIB=1 QT_FORCE_STDERR_LOGGING=1
export ASAN_OPTIONS=detect_leaks=1:abort_on_error=0:strict_string_checks=1:detect_stack_use_after_return=1:print_summary=1
export UBSAN_OPTIONS=print_stacktrace=1:halt_on_error=1:print_summary=1 LSAN_OPTIONS=print_suppressions=0
# Known run times let ctest start the longest tests first.
mkdir -p out/Testing/Temporary
[ -f /srv/base/costs ] && cp /srv/base/costs out/Testing/Temporary/CTestCostData.txt
unset MAKEFLAGS
run_tests() { timeout 60m ctest --test-dir out --no-tests=error --timeout 1200 --output-on-failure \
    --test-output-size-failed 60000 --test-output-truncation middle "$@" 9>&-; }
if [ -z "$ONLY" ] || [ -n "$near" ]; then
    run_tests "${NEAR[@]}" -j "$JOBS" --output-junit /srv/out/tests.xml >/srv/out/tests.log 2>&1
fi
say "$NAME: tested"
if [[ "$NAME" = commit-* ]]; then
    # The question is where a failure starts, so passes are checked twice too.
    run_tests -j "$JOBS" --output-junit /srv/out/again.xml >/srv/out/again.log 2>&1
else
    # A new failure counts if the test also fails three times on its own.
    again="$(report "$NAME" retry)"
    [ -n "$again" ] && run_tests -R "$again" --repeat until-pass:3 --output-junit /srv/out/again.xml >/srv/out/again.log 2>&1
fi
if [ "$NAME" = main ]; then
    cp out/Testing/Temporary/CTestCostData.txt /srv/base/costs
    ccache --trim-dir /srv/base/shared --trim-max-size 40G >/dev/null
fi
report "$NAME" tests
