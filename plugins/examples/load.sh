#!/bin/sh
# Horatio plugin: this machine's load averages as one card with a three-trace chart.
#
# Config: {"id": "load", "plugin": "examples/load.sh", "args": ["4"]}
# The optional first argument is the 1-minute load at which the card turns to
# warning (and is listed on the Alarms card). Without it the card is always ok.
set -eu

read -r one five fifteen _ < /proc/loadavg

level=ok
summary="1 min load $one"
if [ $# -ge 1 ]; then
	level=$(awk -v current_load="$one" -v limit="$1" 'BEGIN { print (current_load + 0 >= limit + 0) ? "warning" : "ok" }')
	if [ "$level" = warning ]; then
		summary="1 min load $one is at or above $1"
	fi
fi

# /proc/loadavg always uses a decimal point, whatever the locale.
printf '{"schema": 1, "cards": [{"id": "load", "title": "Load average", "level": "%s", "summary": "%s",
  "series": {"1m": {"value": %s, "label": "1 min"}, "5m": {"value": %s, "label": "5 min"}, "15m": {"value": %s, "label": "15 min"}},
  "widgets": [{"type": "stat", "series": "1m"}, {"type": "stat", "series": "5m"}, {"type": "stat", "series": "15m"},
              {"type": "chart", "title": "Load", "series": ["1m", "5m", "15m"], "min": 0}]}]}\n' \
	"$level" "$summary" "$one" "$five" "$fifteen"
