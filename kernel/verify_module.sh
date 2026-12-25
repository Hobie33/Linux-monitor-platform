#!/bin/sh
# Run in a disposable Linux environment with a module built for uname -r.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: sudo sh kernel/verify_module.sh path/to/linux_monitor_sched.ko" >&2
    exit 2
fi

python3 -c 'import time
while True:
    time.sleep(0.002)' &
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
PYTHONPATH="$(dirname "$0")/../backend" python3 - "$worker" <<'PY'
import sys
import time

from evidence_window import EvidenceWindow
from kernel_evidence import EVENT_CAPACITY, read_kernel_events

deadline = time.monotonic() + 5
recorder = EvidenceWindow()
first = read_kernel_events()
assert first is not None and first["tid"] == int(sys.argv[1])
recorder.ingest_ring(first)
first_expected = recorder.next_seq
missed_at_first_read = recorder.reader_missed_total
while True:
    current = read_kernel_events()
    assert current is not None
    if current["overwritten"] >= first_expected:
        break
    if time.monotonic() >= deadline:
        raise RuntimeError("Timed out waiting for the kernel event ring to wrap")
    time.sleep(.02)
assert len(current["rows"]) == EVENT_CAPACITY
recorder.ingest_ring(current)
missed_during_pause = recorder.reader_missed_total - missed_at_first_read
assert missed_during_pause == current["overwritten"] + 1 - first_expected
print(f"ring_rows={len(current['rows'])} kernel_overwritten={current['overwritten']} "
      f"reader_missed={missed_during_pause}")
PY
rmmod linux_monitor_sched
loaded=0
test ! -e /dev/linux_monitor_sched
test ! -e /dev/linux_monitor_sched_events
