# Phone notifications (ntfy)

The Python backend can send a notification to your phone when an alarm is raised
or cleared, and when another Horatio dashboard stops answering. It sends through
[ntfy](https://ntfy.sh): either an ntfy server you run yourself (see
[below](#running-your-own-ntfy-server)) or the free public server at ntfy.sh.
Notifications are off until you set them up.

## Set up

Run this as the user the dashboard runs as (not with `sudo`), then restart:

```bash
uv run python python/server.py --setup-notify
sudo systemctl restart horatio
```

`./install.sh` offers the same setup until it is done (`--no-optional` stops the
offer). The command asks:

1. **Where to send.** Choose one:
   - **Your own ntfy server**: you give its address, such as `http://nas:2586`.
   - **ntfy.sh**: the free public server. Anyone who knows a topic name can read
     it, so the setup makes a long random name.
   - **Nowhere**: deletes `notify.json` and turns notifications off.
2. **The topic**: 1-64 letters, digits, `-` or `_`. To get every box's
   notifications in one place, give each box the same topic: paste the topic the
   first box was given.
3. **An access token**, if your server requires one. A blank answer keeps the saved
   token only when the server origin (scheme, host and port) is unchanged; `none`
   clears it. Changing servers requires entering a token for the new server.
4. **Other dashboards to watch**, such as `http://nas:8080`.

It then saves `notify.json` beside `config.json` and sends a test notification.
It also prints what to enter in the ntfy phone app: tap **+**, enter the topic,
and for your own server tick **Use another server** and enter its address. To
send another test later, run `python/server.py --test-notify`.

## What you get

Changes from one alarm-tracker pass, completed plugin run, or service-check round
are grouped into one message, one line per change. These run independently, so
several notifications can arrive within 30 seconds; there is no shared batching
window. Watched-dashboard outages and recoveries send separate notifications.

| Line | When | Priority |
|---|---|---|
| `Alarm: <text>` | An alarm is raised or comes back. Down [service checks](configuration.md#service-checks) are alarms too. | high |
| `Warning: <text>` | A warning-level alarm is raised, such as ZFS capacity or a plugin card at warning. | default |
| `Alarm again: <text>` / `Warning again: <text>` | The same alarm returns at the same or lower severity within `repeat_quiet_hours` (default 24) of successful publication at normal priority. | low |
| `Now an alarm: <text>` / `Now a warning: <text>` | An alarm's severity changes. | high / low |
| `Cleared (after 2 h 5 min): <text>` | The source stops reporting the alarm. | low |
| `nas not responding since 14:02 (http://nas:8080)` | A watched dashboard missed 3 checks in a row, one a minute. | high |
| `nas is back after 37 min` | It answers again. | low |

A watched dashboard counts as answering when its `/api/version` returns 200 with a
version, after any redirects; a login page does not count.
The Lua backend on a router answers that too, so a router can be watched.

Some changes are never sent:

- Collector and host alarms that were already open when Horatio first started
  tracking them. Plugin faults, failures of filesystem collection and a root
  collector that is not reporting are exceptions: these notify even on their
  first observation. A plugin fault first seen after a
  restart may produce an extra notification rather than risk a silent fault.
- Value changes, boots, gaps, and closing or reviewing an alarm.
- A reviewed alarm whose review lapses only because its evidence cannot be read
  right now. New log entries on a reviewed alarm are sent, as a repeat of it.

**Repeats.** After an alarm is successfully published at its normal priority,
returns at the same or lower severity within `repeat_quiet_hours` arrive at low
priority as "again" lines. A higher severity always gets its normal priority,
including a critical fault returning after a warning cleared. Priority is decided
when sending: failed requests and full queues never start the quiet period.
Missing alarm identities and truncated batches do not suppress later alerts.
"Cleared" lines remain low priority. A latched alarm whose fault returns is always
sent at its normal priority. The dashboard and the alarm history still record
every return. Which alarms were sent recently is kept in memory, so after a
restart the first return of each one is sent at its normal priority again.
Filesystem alarms also hold until the reading drops a margin below the threshold
(`clear_margin_percent` in [filesystem alarms](configuration.md#filesystem-alarms)),
so a disk hovering at 85% stays one alarm.

## notify.json

```json
{
  "url": "https://ntfy.sh/horatio-Zp3kq8Xr2mWd5vTb",
  "token": null,
  "repeat_quiet_hours": 24,
  "watch": [
    { "name": "nas", "url": "http://nas:8080" },
    { "name": "router", "url": "http://router.internal:8080" }
  ]
}
```

| Key | Meaning |
|---|---|
| `url` | The topic's full URL: the server address followed by `/<topic>`. |
| `token` | Optional. An ntfy access token sent as `Authorization: Bearer`, for a server or topic that requires one. |
| `repeat_quiet_hours` | Optional, default 24. An alarm that comes back within this many hours of being sent at its normal priority is sent silently. `0` sends every return at normal priority. Setup keeps the saved value; change it by editing the file. |
| `watch` | Optional. Other dashboards to check once a minute. `name` is what the message calls each one. |

The settings are in this file and not in `config.json` because `config.json` is
served to every visitor, and the topic name or token works like a password.
The file is created readable by its owner only and is gitignored. You can edit it
by hand; restart the dashboard to apply. A `notify.json` the dashboard cannot use
stops it from starting, with the reason in the journal, rather than leaving you
without the notifications you asked for.

## Limits

- **No retries.** If ntfy cannot be reached, the message is logged in
  `logs/server.log` and dropped. The alarm is still on the dashboard and in
  `logs/events.jsonl`.
- **A full disk does not stop alarms.** Alarms are sent before they are written
  to `logs/events.jsonl`. If that file cannot be written, one "Alarm history
  cannot be written" message is sent. Observation state continues advancing in
  memory, so escalation, recovery and a later recurrence still notify. Unwritten
  events are kept in memory and retried even on quiet passes, without notifying
  again. They are flushed before state or operator actions are saved. A failed
  state-file save is reported in the log and API without stopping observations
  or startup reconciliation; later observations retry saving. Restarting
  while the disk is unwritable loses this process-local queue; notifications
  still have the separate delivery limits above.
- **A box cannot report its own death.** Have each box watch the other. If every
  box that could send is down, or the house loses power or internet, you get
  silence, not a message.
- **Python backend only.** The Lua backend sends nothing; watch a router from a
  Python box instead.

## Running your own ntfy server

An ntfy server is one program with a short config file; see the
[ntfy install guide](https://docs.ntfy.sh/install/) for packages and Docker.
A minimal `/etc/ntfy/server.yml`:

```yaml
base-url: "http://nas:2586"
listen-http: ":2586"
cache-file: "/var/cache/ntfy/cache.db"
```

The phone must be able to reach that address. With [Tailscale](https://tailscale.com)
on the phone and the boxes, use the box's Tailscale name. Anything that can reach
the port can read and post, so if the port is reachable from outside your own
network, firewall it or turn on ntfy's access control. To use access control, set
`auth-file` and `auth-default-access: "deny-all"`, then create a user and a token
(`ntfy user add`, `ntfy token add`) and give the token to `--setup-notify`.

On Android the app keeps a connection open to your server, so messages arrive at
once. Messages wait on the server for 12 hours by default (`cache-duration`) while
the phone is offline.

**Two boxes watching each other.** If ntfy runs on only one box and that box
goes down, the other has nowhere to send "not responding". Run ntfy on both
boxes and point each box's `notify.json` at its own server. Then subscribe the
phone to the same topic on both servers. (On ntfy.sh this does not come up: both
boxes send to the same public server.)

**Sending to the box's own server.** Give `--setup-notify` the address
`http://localhost:2586` on the box that runs ntfy. Sending then needs no name
lookup, so a router or DNS outage cannot stop the "router not responding"
message. The phone still subscribes using the box's own address; setup reminds you.
