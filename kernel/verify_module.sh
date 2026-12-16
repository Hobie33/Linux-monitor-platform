#!/bin/sh
# Run in a disposable Linux environment with a module built for uname -r.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: sudo sh kernel/verify_module.sh path/to/linux_monitor_sched.ko" >&2
    exit 2
fi

python3 -c 'import time
while True:
    time.sleep(0.02)' &
worker=$!
loaded=0
cleanup() {
    kill "$worker" 2>/dev/null || true
    wait "$worker" 2>/dev/null || true
    if [ "$loaded" -eq 1 ]; then
        rmmod linux_monitor_sched
    fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

insmod "$1" "tid=$worker"
loaded=1
sleep 1
snapshot=$(cat /dev/linux_monitor_sched)
printf '%s\n' "$snapshot"
printf '%s\n' "$snapshot" | awk -v tid="$worker" '
    $1 == "tid" && $2 == tid { correct_tid = 1 }
    $1 == "samples" && $2 > 0 { has_samples = 1 }
    END { exit !(correct_tid && has_samples) }'
rmmod linux_monitor_sched
loaded=0
test ! -e /dev/linux_monitor_sched
