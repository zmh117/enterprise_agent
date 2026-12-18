#!/bin/sh
# Isolated, generated SVN data only. Run at repository root after building the three test images.
set -eu
probe="$PWD/backend/tests/support/source_index_probe.py"
test -f "$probe"
volume=$(docker volume create)
trap 'docker volume rm "$volume" >/dev/null' EXIT

initialize() {
    docker run --rm --network none --read-only --tmpfs /storage/state:rw,mode=750 \
        -v "$volume:/storage/checkout" -e CODE_INIT_STATE_HOST_PATH=/tmp/probe ea-index-init:verify
}

probe_node() {
    case "$1" in
        create|update|back|rebuild) user=10003:10010; image=ea-index-sync:${sync_tag:-verify}; access=rw ;;
        baseline) user=10002:10002; image=ea-index-runtime:${base_tag:-coverage-base}; access=ro ;;
        verify|benchmark|cancel) user=10002:10002; image=ea-index-runtime:verify; access=ro ;;
        *) exit 2 ;;
    esac
    docker run --rm --network none --read-only --user "$user" --group-add 10010 \
        --tmpfs /tmp:rw,size=256m,mode=1777 -e CODE_SOURCE_INDEX_ENABLED=true \
        -v "$volume:/volume:$access" -v "$probe:/probe.py:ro" \
        --entrypoint python "$image" -Bu /probe.py "$1"
}

dual_read() {
    probe_node "$1" &
    node_a=$!
    probe_node verify &
    node_b=$!
    result=0
    wait "$node_a" || result=1
    wait "$node_b" || result=1
    return "$result"
}

if [ "${SOURCE_INDEX_COMPARE_RECOVERY:-0}" = 1 ] || [ "${SOURCE_INDEX_COMPARE_BASELINE:-0}" = 1 ]; then
    if [ "${SOURCE_INDEX_COMPARE_RECOVERY:-0}" = 1 ]; then base_tag=recovery-base; fi
    initialize
    sync_tag=recovery-base
    probe_node create
    probe_node baseline
    docker volume rm "$volume" >/dev/null
    volume=$(docker volume create)
fi
sync_tag=verify
initialize
probe_node create
dual_read verify
probe_node update
dual_read cancel
probe_node back
probe_node verify
probe_node rebuild
initialize
probe_node benchmark
