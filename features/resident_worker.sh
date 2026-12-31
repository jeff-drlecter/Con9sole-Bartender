#!/bin/sh
# Fixed numeric lookup, using only shell builtins. Slot 0 is the liveness
# sentinel. The owner probes every slot and checks every response.
set -eu
[ "$#" -ge 4 ] && [ "$#" -le 20 ] && [ "$1" = -1 ] || exit 1
index=0
for value do
    case "$index" in
        0) ;;  # sentinel checked above
        1) case "$value" in [0-9]|[1-8][0-9]|9[0-5]) ;; *) exit 1 ;; esac ;;
        2) case "$value" in 0|1) ;; *) exit 1 ;; esac ;;
        3) case "$value" in [0-9]|[12][0-9]|3[0-5]) ;; *) exit 1 ;; esac ;;
        *) case "$value" in [0-4]) ;; *) exit 1 ;; esac ;;
    esac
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
