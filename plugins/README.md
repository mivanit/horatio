# Plugin cards

A plugin is a script in this folder that Horatio runs on a schedule. It prints
JSON describing one or more cards, and the dashboard shows them like any other
card: values, meters, charts with several traces, text rows, a warning or
critical state, history, and rows on the Alarms card. Python backend only.

Use one to show what Horatio doesn't measure itself, for example a queue length
or disk use reported by a service on another machine.

## Setup

1. Put the script here, for example `plugins/nas.py`. Anything other than a
   `.py` file needs the executable bit and a `#!` line.
2. Add an entry to `plugin_cards` in `config.json`:

   ```json
   "plugin_cards": [
     {"id": "nas", "plugin": "nas.py", "title": "NAS", "interval": 30,
      "info": "Jobs waiting for a worker on the NAS.",
      "args": ["--verbose"], "options": {"url": "http://nas.lan:8080/api/status"}}
   ]
   ```

3. Restart Horatio: `sudo systemctl restart horatio`.

| Key | Rule |
|---|---|
| `id` | required; `[a-z0-9][a-z0-9_-]{0,31}`; unique |
| `plugin` | required; the file name here, or `examples/<name>` for a shipped example |
| `title` | the title of any card that sets none; default the `id` |
| `info` | optional public Info text for every card from this entry; overrides script text, including on the initial placeholder; `""` hides help, omitted/`null` uses the script's text |
| `interval` | seconds between runs, 10-86400; default 60 |
| `timeout` | seconds a run may take, 1-60; default 10 |
| `history` | `true` stores the cards' values in the history file; default `false` |
| `args` | a list of strings passed as command-line arguments (no shell) |
| `options` | any JSON object, passed to the script on stdin |

A wrong entry stops Horatio at start with a message naming it. A missing or
broken script does not: its card shows the error.

Config changes, including `info`, require a Horatio restart. Configured Info text
has the same 600-character limit and text scrubbing as card output below.

`config.json` is served to anyone who opens the dashboard, so no passwords or
tokens go in an entry. Put a token in a file here (`plugins/nas.token`) and
have the script read it; the script's working directory is `plugins/`.

Treat all plugin output as public: `/api/plugin-cards` serves series labels,
row text, summaries, Info text and failure details to anyone who can reach the
dashboard.
With `history: true`, card titles, series labels and values are stored permanently
in `history.jsonl`. Alarm titles/summaries also enter `events.jsonl`, even without
metric history enabled. Row text is currently served live rather than stored in
metric history; it is still public. **Do not put people's names, other personal
data, or secrets in any of these fields.** Use non-identifying short IDs instead.

Files at the top of this folder are yours: updates never touch them. Shipped
examples live in `examples/` and may change with an update; to change one,
copy it up a level first.

## Running

- A `.py` script runs under Horatio's own Python in isolated mode
  (`python -I`), so Horatio's installed packages are available, but a helper
  file next to the script cannot be imported.
- Anything else is executed directly: `plugins/<file> <args...>`.
- The working directory is `plugins/`; the environment is the service's.
- Standard input gets one JSON object, which the script may ignore:
  `{"schema": 1, "id": "<entry id>", "options": {...}}`.
- One run at a time per entry. A run that outlasts `timeout` is killed with
  everything it started.
- Stderr is for short notes: past about 64 KiB Horatio stops reading it, so a
  script that keeps writing there blocks until its `timeout`.
- Under systemd the only writable scratch space is `/tmp` (private to the
  service, cleared on restart).

## Output

Print one JSON object, at most 64 KiB, and exit 0:

```json
{"schema": 1, "cards": [
  {"id": "queue", "title": "NAS queue", "level": "warning", "summary": "12 jobs queued",
   "info": "Queued jobs waiting for a worker. The script warns when more than 10 are queued.",
   "series": {"depth":   {"value": 12, "label": "Queue depth", "unit": "jobs"},
              "disk":    {"value": 71, "label": "Disk", "unit": "%"},
              "rx_mbps": {"value": 3.1, "label": "In", "unit": "MB/s"},
              "tx_mbps": {"value": 0.4, "label": "Out", "unit": "MB/s"}},
   "widgets": [{"type": "stat", "series": "depth"},
               {"type": "meter", "series": "disk", "max": 100},
               {"type": "chart", "title": "Throughput", "series": ["rx_mbps", "tx_mbps"], "min": 0},
               {"type": "rows", "title": "Workers",
                "rows": [{"label": "worker-1", "text": "idle", "level": "ok"},
                         {"label": "Version", "text": "2.4"}]}]}
]}
```

The smallest useful plugin (`{"id": "load", "plugin": "load.sh"}`):

```sh
#!/bin/sh
read -r one five fifteen _ < /proc/loadavg
echo "{\"schema\":1,\"cards\":[{\"id\":\"load\",\"series\":{\"1m\":{\"value\":$one},\"5m\":{\"value\":$five},\"15m\":{\"value\":$fifteen}}}]}"
```

**Series are the data.** A series is a named number: `value` (a number or
`null` for unknown; never use 0 for unknown), optional `label` (default: the
name) and `unit`. Series names match `[A-Za-z0-9][A-Za-z0-9_.-]{0,31}`.
Changing a series' unit starts a fresh live trace for that series. Stored history
keeps the earlier measurements and displays different units as separate traces.

**One level per card.** `level` is `ok`, `warning` or `critical` (default
`ok`). It colours the card (orange for warning, red for critical) and puts a
row on the Alarms card. `summary` is where the script says why. Horatio
compares nothing itself: any limits are the script's.

Card alarms use the existing `plugin_cards` source and `card/<entry>.<card>` key.
Their raised/changed/cleared events, occurrence start and initial severity survive
restarts. Failed runs (including invalid output and timeouts) hold previous alarms;
they do not prove recovery. Held alarms can be closed through the existing
password-protected alarm action. `alarm_latch` can require manual closure after a
successful run clears an alarm; see [alarm configuration](../docs/configuration.md#alarm-lifecycle).
Evidence-token review for plugins is not implemented.

**Widgets are the layout**, drawn top to bottom. With no `widgets`, a card
shows one `stat` per series.

| Widget | Fields | Shows |
|---|---|---|
| `stat` | `series` | the value with its label and unit |
| `meter` | `series`, `max` (above 0, default 100) | a bar |
| `chart` | `series` (1-8 names), optional `title`, `min`, `max` | one trace per series over time |
| `rows` | optional `title`; `rows`: up to 32 of `{label, text, level?}` | text lines; a `level` adds a coloured dot |

Card fields: `id` (required, same rule as an entry id, unique in the run),
optional `title`, `summary`, `info`, `level`, `wide` (`true`: full width), `series`
(at most 16), `widgets` (at most 16). At most 8 cards per run. A card's id on
the dashboard is `<entry id>.<card id>`. A card missing from a later run is
removed from the page.

`info` is optional plain text for the card's **ⓘ** panel. There is no generic
plugin explanation; without text, the button is hidden. Script text updates on
each successful run; omit it, use `null` or an empty string to remove it. A failed
run retains the last successful script text, like the card's title. An entry's
configured `info` overrides script text for all its cards, including during failed
runs. It is public through `/api/plugin-cards`; do not include secrets. HTML and
Markdown are displayed as text.

To report a failure, print `{"schema": 1, "error": "what went wrong"}`.

Strings are trimmed (title 60 characters, summary 120, info 600, label 40,
unit 12, row text 120, error 200). Control characters and bidirectional overrides in any
text become `�`. Unknown keys are ignored. Anything else that breaks
these rules fails the whole run: a mistyped `level` is an error, not `ok`, and
a quoted number is an error, not null.

## Debugging

`/api/plugin-cards` reports each entry's latest run under `entries`. A failed
run carries a failure report: what kind of failure, where in the output, which
rule, what was there, and the first 4 KiB of stdout and 2 KiB of stderr.

```bash
curl -s http://<host>:8080/api/plugin-cards | python3 -m json.tool
```

```json
"entries": {"nas": {
  "status": "error", "ts": 1795990788.0, "duration_ms": 412,
  "detail": "cards[0].level: level must be ok, warning or critical, got \"crit\"",
  "failure": {"kind": "invalid_output", "where": "cards[0].level",
              "problem": "level must be ok, warning or critical", "got": "\"crit\"",
              "argv": ["nas.py", "--verbose"], "exit_code": 0,
              "stdout": "{\"schema\": 1, \"cards\": [{\"id\": \"queue\", \"level\": \"crit\"}]}",
              "stdout_bytes": 58, "stdout_truncated": false,
              "stderr": "", "stderr_truncated": false, "contract": "..."}}}
```

`kind` is one of `not_found`, `not_executable`, `spawn_failed`, `timeout`,
`exit_status`, `output_too_large`, `invalid_json`, `invalid_output`,
`script_error` (the script printed `{"error": ...}`), `internal_error` (unexpected
server-side processing failure; details are in the server log) and `runner_stalled`.
Changes of outcome are also logged to `logs/server.log`.

To run a script by hand as Horatio would, from `plugins/`:

```bash
echo '{"schema":1,"id":"nas","options":{"url":"http://nas.lan:8080/api/status"}}' \
  | python3 nas.py --verbose | python3 -m json.tool
```

**Never print a secret to stdout or stderr.** Both are shown in the API to
anyone who can open the dashboard. Keep tokens out of error messages, don't
print a URL that carries credentials, and don't let a traceback escape where it
could show a header: catch errors and print `{"error": ...}` with only what is
safe. The shipped `examples/http-json.py` does this.

## Examples

- `examples/load.sh`: load averages as three traces of one chart; an optional
  argument is the 1-minute load that turns the card to warning.
- `examples/http-json.py`: fetch a JSON document and show chosen values as
  stats, meters, chart traces and rows, with warning and critical limits of
  its own; a bearer token from a file. Its docstring lists the options. A
  value without a `key` is named after its path, without leading `_` or `@`,
  cut to 32 characters, with `_2`, `_3` added to a name already used.

## Trust

A plugin is code you installed. It runs as the Horatio service with all of its
access: it can read the checkout, reach the network, and write under `logs/`,
including `logs/alarm-actions/`, which closes alarms. Horatio checks what a
plugin prints, because the remote data it relays is the untrusted part, but it
does not defend against the plugin itself.

## Limits

- A server restart forgets live chart windows. Alarm occurrences and their
  start times persist; values with `history: true` stay in the history file.
- A script that puts itself in a new session escapes the kill on timeout.
- A script printing several cards cannot mark one of them unknown; it can set
  its values to `null` or fail the whole run.
- Shell scripts: a comma-decimal locale (`LC_NUMERIC`) breaks numbers written
  with `printf`; print numbers you read, or set `LC_ALL=C`.
- Plugins have nothing to do with Glances plugins, which are the server's
  built-in metric sources.
