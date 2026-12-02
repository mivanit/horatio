# Container collection without dashboard socket access

The Python dashboard can read container state and resource measurements from a
root-owned collector. Only that collector connects to Docker. The dashboard and
its Glances child do not require Docker socket access in collector mode, and
the installer hides the socket from them when `containers.source` is
`"collector"` (`InaccessiblePaths=` for /run/docker.sock in horatio.service).
That covers only the socket present when the dashboard starts: one Docker
creates later (Docker started after Horatio, or restarted without socket
activation) is visible again. What actually keeps the dashboard out of Docker is
its user (the one that ran `install.sh`) not being in the `docker` group; the
installer warns if it is. Remove it with `sudo gpasswd -d <user> docker`, then
rerun `./install.sh`, which restarts the dashboard without the group. Direct `source: "docker"` mode retains
local socket access even when the root collector is installed. After changing
`containers.source`, rerun `./install.sh --no-optional` to update the service's
socket permissions and restart it. Installing the collector alone does not
change the dashboard's selected source.

The collector is a standalone Python 3.10+ program using the standard library.
It is installed at /usr/local/bin/health-containers.py; the systemd service
uses /usr/bin/python3 with isolated imports, not the dashboard checkout or virtual
environment. Its Docker connection is the local /var/run/docker.sock. Remote
Docker endpoints remain a feature of direct dashboard collection.

## Configuration and scheduling

From the checkout, install just this collector alongside the dashboard:

```bash
./install.sh --container-collector --no-optional
```

This does not install SMART or BMC collection. Existing installations are detected
on subsequent updates. Use both `--collector --container-collector` when both
groups are wanted. Existing configuration is preserved.

In the dashboard's `config.json`, select the source and the actual container names:

```json
"containers": {
  "enabled": true,
  "source": "collector",
  "expected": [{"id": "photos", "name": "immich_server"}]
}
```

After selecting or changing `source`, rerun `./install.sh --no-optional` so the
service's socket permissions match the selected mode; the installer also restarts
the dashboard. For other dashboard configuration changes, restart
`horatio.service`. The direct-mode `check_interval` is ignored by this source.
The dashboard reads the local file
once per second without making Docker requests. A source observation counts once;
missed sequences break confirmation/recovery continuity. Independent availability
checks detect a stopped collector even if its snapshot never changes.

The root collector reads /etc/horatio/config.json:

    {
      "containers": {
        "enabled": true,
        "every_s": 60
      }
    }

Collection is disabled by default. The interval defaults to 60 and must be an
integer from 10 through 300 seconds. Restart horatio-containers.service after
editing this configuration. The root service owns the schedule: there is no
systemd timer interval or dashboard polling interval to keep synchronized.

The service reads immediately, then schedules from each round's monotonic start
time. It does not overlap rounds or replay missed slots. A round runs in an
isolated child with a deadline of 75% of the interval, capped at 20 seconds. The
child stops its own Docker requests 2 seconds before that, so a normal overrun
is reported by the child itself; the parent kills a child that is still running
at the deadline. Requests have a maximum three-second socket timeout and at most
eight concurrent requests. Deadline failures are published as collection errors. An exceptional
OS delay that overruns the interval causes a full-interval wait, not a catch-up
burst.

The collector runs independently of BMC and SMART collection. Invalid container
configuration publishes an error without making Docker requests or changing the
other collectors. The configuration is loaded once: correcting it requires a
restart. A disabled collector publishes a disabled snapshot and exits normally.
Systemd restarts unexpected process failures.

The dashboard still owns containers.enabled, containers.source and
containers.expected. Select source "collector" to use the snapshot. Turning
root collection off while dashboard expectations remain enabled makes collection
unavailable; it does not retire those expectations.

After setting the root configuration, run:

```bash
sudo systemctl restart horatio-containers.service
```

To remove only container collection, use
`sudo bash collector/install.sh --uninstall --containers`. Hardware collectors,
dashboard configuration and history remain. If dashboard container monitoring is
still enabled, unavailable collection is reported until that policy is changed.
`./install.sh --uninstall` removes the dashboard and all installed collectors.

The API reports the effective interval and observation age. An observation older
than three intervals is stale; collection alarm confirmation uses distinct
expected deadlines. Increasing the interval increases detection and recovery
latency. Existing container startup grace and strict expectation rules apply;
restarting the root collector does not restart that grace period.

## Measurements and limits

The collector uses Docker's structured list, inspect and stats APIs, negotiating
an API version in the supported range 1.41–1.51. Unsupported daemon versions fail
with a visible error. It inventories stopped containers as well as running ones.
At most 512 containers and 8 MiB per Docker response are accepted.

Lifecycle and resources have separate outcomes. An inspection failure cannot
become a successful empty inventory. A container disappearing between list and
inspect gets one bounded relist; unresolved races leave lifecycle unknown. A
failed resource read leaves valid lifecycle and other containers' metrics intact.

Resource measurements include CPU, adjusted RAM and its limit, disk read/write
rates, and network receive/transmit rates. CPU and I/O rates require compatible
consecutive samples. On the first sample, memory can be available while rates are
unknown. Rates reset on collector restart, changed container execution, counter
regression, or a sample gap longer than three collection intervals. Changes in
the measured network-interface or disk-counter sets also break the affected rate
baseline. Unsupported measurements remain null, not zero.

Memory follows Docker's Linux cache subtraction: total_inactive_file for cgroup
v1 and inactive_file for v2. Without usable cache evidence, adjusted RAM is
unknown. CPU can exceed 100% when a container uses more than one CPU. Resource
counter baselines remain in memory and are never saved as raw Docker payloads.
See [Docker's statistics documentation](https://docs.docker.com/reference/cli/docker/container/stats/).

The collector verifies the container's execution identity after reading stats.
A restart during that read makes its resource sample unavailable. This remains
sampled monitoring: brief changes between samples may not be observed.

History preserves resource sample identities and read times. Repeated cached
samples have retained styling; stale observations are gaps. A single unavailable
field does not remove valid memory or other containers' measurements.

## Snapshot

Only the service parent publishes /var/lib/horatio/containers.json, replacing
it atomically. The file is root-owned and mode 0644. The root-owned directory is
readable by the dashboard; no extra dashboard write or socket permission is
needed. A lock beside the snapshot prevents simultaneous service/manual writers.

Schema 1 includes host boot identity, collector run identity, observation
sequence, effective interval, monotonic/wall observation times, completion time,
collection outcome and allowlisted container rows. Each row preserves its
inspection and resource observation times. The consumer can identify cached
observations and distinguish them from new checks.

Public rows contain container ID/name, state, health, restart count, execution
start time, resource validity and numeric measurements. Raw inspect output,
environment variables, mount paths, health-command output and Docker error
bodies are never published.

For a deliberate one-shot diagnostic, the installed program accepts --once.
It uses the same writer lock and will refuse to run alongside the service.
Production path overrides require a root invocation; they are not dashboard
configuration or HTTP parameters.
