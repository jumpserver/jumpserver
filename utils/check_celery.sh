#!/bin/bash

set -e

now=$(date +%s)
mtime=(-c %Y)
if [[ $OSTYPE == darwin* ]]; then
    mtime=(-f %m)
fi

check_workers() {
    local queues file updated
    for queues in "$@"; do
        file="/tmp/worker_heartbeat_$queues"
        [[ -f $file ]] || return 1
        updated=$(stat "${mtime[@]}" "$file") || return 1
        (( now - updated < 20 )) || return 1
    done
}

# A stale heartbeat from a previous layout must not mask the active workers.
check_workers ansible,celery,notifications ||
    check_workers celery,notifications ansible ||
    check_workers ansible,celery notifications ||
    check_workers ansible celery notifications
