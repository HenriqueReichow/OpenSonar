#!/bin/sh
# The service (commands 4545, pings 4546, open to the vehicle network) and the web page (9450).
opensonar server --bind 0.0.0.0 &
exec opensonar web --port 9450 --data /data
