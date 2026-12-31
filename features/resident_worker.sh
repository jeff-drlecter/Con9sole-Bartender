#!/bin/sh
# Fixed numeric lookup, using only shell builtins. Slot 0 is the liveness
# sentinel. The owner probes every slot and checks every response.
set -eu
[ "$#" -ge 4 ] && [ "$#" -le 20 ] && [ "$1" = -1 ] || exit 1
index=0
for value do
    if [ "$index" = 1 ]; then
        # Private Tonight only: 24 layouts x 2 ordering policies.
        case "$value" in [0-9]|[1-3][0-9]|4[0-7]) ;; *) exit 1 ;; esac
    else
        case "$value" in -1|0|1|2|3|4) ;; *) exit 1 ;; esac
    fi
    index=$((index + 1))
done
while IFS=' ' read -r serial slot; do
    case "$serial" in ''|*[!0-9]*) exit 1 ;; esac
    case "$slot" in [0-9]|1[0-9]) ;; *) exit 1 ;; esac
    [ "$slot" -lt "$#" ] || exit 1
    index=0
    for value do
        if [ "$index" = "$slot" ]; then
            printf '[%s,%s]\n' "$serial" "$value"
            break
        fi
        index=$((index + 1))
    done
done
