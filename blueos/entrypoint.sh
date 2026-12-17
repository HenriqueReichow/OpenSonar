#!/bin/sh
# The service (commands 4545, pings 4546, open to the vehicle network) and the web page (9450).
set -eu
opensonar server --bind 0.0.0.0 &
SRV_PID=$!
opensonar web --port 9450 --data /data &
WEB_PID=$!

shutdown() {
    kill -TERM "$WEB_PID" "$SRV_PID" 2>/dev/null || true
    wait "$SRV_PID" 2>/dev/null || true
    wait "$WEB_PID" 2>/dev/null || true
    exit 0
}
trap shutdown TERM INT

while kill -0 "$SRV_PID" 2>/dev/null && kill -0 "$WEB_PID" 2>/dev/null; do
    sleep 1
done
kill -TERM "$WEB_PID" "$SRV_PID" 2>/dev/null || true
wait "$SRV_PID" 2>/dev/null || true
wait "$WEB_PID" 2>/dev/null || true
exit 1
