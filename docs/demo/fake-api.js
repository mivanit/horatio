// Fake Horatio backend for the static demo (docs/README.md). Loaded before the
// real frontend, it replaces fetch() and answers every /api/* and /config.json
// request with synthetic data for an invented homelab box. Values come from
// deterministic smooth noise over wall-clock time, so live polls drift and
// /api/history serves the same series the live view would have recorded.
(function () {
  'use strict';

  // ---- smooth deterministic noise ----------------------------------------
  // Integer hash -> [0, 1).
  function hash(seed, i) {
    let h = (seed ^ Math.imul(i | 0, 0x9e3779b1)) >>> 0;
    h = Math.imul(h ^ (h >>> 16), 0x85ebca6b) >>> 0;
    h = Math.imul(h ^ (h >>> 13), 0xc2b2ae35) >>> 0;
    return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
  }
  const seeds = new Map();
  function seedOf(key) {
    let s = seeds.get(key);
    if (s === undefined) {
      s = 2166136261;
      for (let i = 0; i < key.length; i++) s = Math.imul(s ^ key.charCodeAt(i), 16777619) >>> 0;
      seeds.set(key, s);
    }
    return s;
  }
  // Value noise in [0, 1]: one random value per `period` seconds, smoothstepped between.
  function noise(key, t, period) {
    const x = t / period, i = Math.floor(x), f = x - i, s = seedOf(key);
    const a = hash(s, i), b = hash(s, i + 1), u = f * f * (3 - 2 * f);
    return a + (b - a) * u;
  }
  // Slow drift plus fast jitter, in [0, 1].
  const wander = (key, t, slow = 900, fast = 12) => 0.75 * noise(key + ':s', t, slow) + 0.25 * noise(key + ':f', t, fast);
  // Daily load cycle in [0, 1], busiest mid-afternoon (local time).
  function diurnal(t) {
    const d = new Date(t * 1000), hour = d.getHours() + d.getMinutes() / 60;
    return 0.5 - 0.5 * Math.cos(2 * Math.PI * (hour - 3) / 24);
  }
  // The most recent local 02:40 at or before t: when the nightly backup finished.
  function lastBackupEnd(t) {
    const d = new Date(t * 1000);
    d.setHours(2, 40, 0, 0);
    if (d.getTime() / 1000 > t) d.setDate(d.getDate() - 1);
    return d.getTime() / 1000;
  }
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  const r1 = v => Math.round(v * 10) / 10;
  const r2 = v => Math.round(v * 100) / 100;
  const GiB = 1024 ** 3;

  // ---- the fake host ------------------------------------------------------
  const THREADS = 16;
  const MEM_TOTAL = 64 * GiB, SWAP_TOTAL = 8 * GiB;
  const GPUS = [
    { name: 'NVIDIA GeForce RTX 3090', memMiB: 24576, limitW: 350, idleW: 22, maxOp: 90, slowdown: 98 },
    { name: 'NVIDIA GeForce RTX 3060', memMiB: 12288, limitW: 170, idleW: 12, maxOp: 93, slowdown: 100 },
  ];
  const PING_TARGETS = ['1.1.1.1', '192.168.1.1'];
  // Filesystems Glances reports, and the block devices behind them.
  const FILESYSTEMS = [
    { device: 'nvme0n1p2', mnt: '/', fs: 'ext4', size: 1.8e12, used: 0.71e12, inodes: 120e6 },
    { device: 'md0', mnt: '/mnt/storage', fs: 'ext4', size: 7.9e12, used: 5.6e12, inodes: 240e6 },
    { device: 'sdc1', mnt: '/mnt/backup', fs: 'ext4', size: 3.9e12, used: 1.45e12, inodes: 240e6 },
    { device: 'tank/library', mnt: '/tank/library', fs: 'zfs', size: 7.9e12, used: 3.2e12, inodes: 0 },
  ];
  // Raw diskio includes every layer; /disk-io selects whole devices only.
  const DISKIO = ['nvme0n1', 'nvme0n1p1', 'nvme0n1p2', 'sda', 'sdb', 'md0', 'sdc', 'sdc1', 'sdd'];
  // Historical events are anchored once per page load: refreshing a chart must
  // not move an old incident along the timeline or give it a new occurrence ID.
  const ALARM_ANCHOR = Math.floor(Date.now() / 1000);
  // Each fan stall spans a history interval, so both incidents can be found in
  // the metric charts as well as the event timeline, regardless of grid phase.
  const FAN_INCIDENTS = [{ offset: -12 * 3600, duration: 600 }, { offset: -45 * 60, duration: 600 }];
  const GPU_INCIDENT = { offset: -7 * 3600, duration: 1080 };
  const duringIncident = (t, { offset, duration }) => t >= ALARM_ANCHOR + offset && t < ALARM_ANCHOR + offset + duration;
  const BOOT = ALARM_ANCHOR - (23 * 86400 + 4 * 3600 + 17 * 60);
  const PROCS = [
    { pid: 48211, name: 'python3', path: '/home/alice/venvs/ml/bin/python3 train.py --config runs/vit-b16.yaml', user: 'alice', cpu: 6.1, rss: 9.2, thr: 38, gpu: [0, 18800], gpuWork: true },
    { pid: 1873, name: 'jellyfin', path: '/usr/lib/jellyfin/bin/jellyfin', user: 'jellyfin', cpu: 1.4, rss: 1.1, thr: 42, gpu: [1, 640] },
    { pid: 2290, name: 'ollama', path: '/usr/local/bin/ollama serve', user: 'ollama', cpu: 0.6, rss: 2.3, thr: 24, gpu: [1, 5300] },
    { pid: 1022, name: 'postgres', path: '/usr/lib/postgresql/16/bin/postgres -D /var/lib/postgresql/16/main', user: 'postgres', cpu: 0.9, rss: 0.6, thr: 1 },
    { pid: 1554, name: 'syncthing', path: '/usr/bin/syncthing serve --no-browser', user: 'alice', cpu: 0.7, rss: 0.25, thr: 21 },
    { pid: 988, name: 'dockerd', path: '/usr/bin/dockerd -H fd://', user: 'root', cpu: 0.3, rss: 0.12, thr: 30 },
    { pid: 1201, name: 'glances', path: '/opt/horatio/.venv/bin/python -m glances -w --disable-webui', user: 'horatio', cpu: 0.8, rss: 0.09, thr: 6 },
    { pid: 1199, name: 'uvicorn', path: '/opt/horatio/.venv/bin/python python/server.py', user: 'horatio', cpu: 0.4, rss: 0.07, thr: 5 },
    { pid: 1460, name: 'smbd', path: '/usr/sbin/smbd --foreground --no-process-group', user: 'root', cpu: 0.1, rss: 0.03, thr: 1 },
    { pid: 905, name: 'tailscaled', path: '/usr/sbin/tailscaled --state=/var/lib/tailscale/tailscaled.state', user: 'root', cpu: 0.2, rss: 0.05, thr: 14 },
    { pid: 1302, name: 'nginx', path: 'nginx: worker process', user: 'www-data', cpu: 0.05, rss: 0.01, thr: 1 },
    { pid: 3317, name: 'restic', path: '/usr/bin/restic backup /mnt/storage --exclude-caches', user: 'root', cpu: 0.0, rss: 0.0, thr: 9, backup: true },
  ];

  // Everything that moves, at time t (epoch seconds). Live polls and history share it.
  // A history record asks for its own t several times (snapshots, processes): keep the last.
  let lastT = null, lastState = null;
  function state(t) {
    if (t !== lastT) { lastState = computeState(t); lastT = t; }
    return lastState;
  }
  function computeState(t) {
    const d = diurnal(t);
    // The training job runs in multi-hour stretches; the backup nightly 02:00-02:40.
    const gpuHot = duringIncident(t, GPU_INCIDENT);
    const training = gpuHot || noise('job', t, 5400) > 0.3;
    const hour = new Date(t * 1000).getHours() + new Date(t * 1000).getMinutes() / 60;
    const backup = hour >= 2 && hour < 2.67;

    const cores = [];
    for (let i = 0; i < THREADS; i++) {
      let v = 2 + 30 * d * wander('core' + i, t, 600, 6) + 6 * noise('spike' + i, t, 3) ** 4 * 10;
      if (training && i < 3) v += 55 + 25 * noise('train' + i, t, 8);   // the data loader pins a few cores
      if (backup && i === 5) v += 60;
      cores.push(r1(clamp(v, 0.3, 100)));
    }
    const cpu = r1(cores.reduce((s, v) => s + v, 0) / THREADS);

    const memUsed = MEM_TOTAL * (0.22 + 0.12 * d + 0.05 * wander('mem', t, 1800, 60) + (training ? 0.16 : 0));
    const swapUsed = SWAP_TOTAL * (0.04 + 0.03 * noise('swap', t, 7200));

    const gpus = GPUS.map((g, i) => {
      const busy = i === 0 ? training : noise('gpu1busy', t, 1200) > 0.55;
      const util = busy ? 78 + 20 * wander('gpuu' + i, t, 300, 4) : 2 * wander('gpuidle' + i, t, 60, 5);
      const memMiB = i === 0 ? (training ? 19200 : 420) : 6100 + (busy ? 900 : 0);
      const temp = i === 0 && gpuHot ? 88 : 34 + (busy ? 36 : 4) * (0.8 + 0.2 * wander('gput' + i, t, 600, 30));
      const power = g.idleW + (busy ? (g.limitW - g.idleW) * (0.75 + 0.2 * wander('gpup' + i, t, 120, 4)) : 3 * noise('gpupi' + i, t, 20));
      const fanPercent = Math.round(clamp(20 + 0.65 * util + 4 * noise('gpufan' + i, t, 60), 0, 100));
      return { util: r1(util), memMiB: Math.round(memMiB), memPct: r1(memMiB / g.memMiB * 100), temp: Math.round(temp), power: r1(power), fanPercent };
    });

    // MB/s, bursty: a cube of noise is mostly low with occasional peaks.
    const netIn = 0.05 + 6 * d * noise('netin', t, 40) ** 3 + 0.4 * noise('netinf', t, 5) + (backup ? 0.5 : 0);
    const netOut = 0.03 + 2.5 * noise('netout', t, 60) ** 4 + 0.2 * noise('netoutf', t, 5) + (backup ? 38 : 0);
    const disk = {
      'nvme0n1p2': [0.2 + 30 * noise('nvr', t, 30) ** 5 + (training ? 45 * wander('nvtr', t, 120, 3) : 0), 0.5 + 6 * noise('nvw', t, 20) ** 3],
      'md0': [0.1 + 8 * noise('mdr', t, 50) ** 4 + (backup ? 160 : 0), 0.2 + 4 * noise('mdw', t, 80) ** 4],
      'sdc1': [0.05 * noise('bkr', t, 30), 0.02 + (backup ? 120 * (0.8 + 0.2 * noise('bkw', t, 6)) : 0)],
    };

    const pkg = 36 + 0.45 * cpu + 3 * wander('pkg', t, 300, 10);
    const coreTemps = [];
    for (let i = 0; i < THREADS / 2; i++) {
      coreTemps.push(Math.round(pkg - 4 + (cores[i] + cores[i + THREADS / 2]) / 2 * 0.15 + 3 * noise('ct' + i, t, 20)));
    }
    const fans = {
      'FAN1': Math.round((900 + 14 * pkg + 200 * noise('fan1', t, 40)) / 75) * 75,
      'FAN2': Math.round((850 + 12 * pkg + 200 * noise('fan2', t, 40)) / 75) * 75,
      'FAN3': Math.round((1100 + 10 * Math.max(...gpus.map(g => g.temp)) + 150 * noise('fan3', t, 40)) / 75) * 75,
    };
    // Match the fan event readings; GPU heat above also drives the exhaust fan.
    if (FAN_INCIDENTS.some(incident => duringIncident(t, incident))) fans.FAN1 = 250;
    const cpuW = 28 + 1.6 * cpu * (0.9 + 0.2 * noise('cpuw', t, 10));
    const dramW = 7 + 0.04 * cpu + 2 * noise('dramw', t, 30);
    const totalW = cpuW + dramW + gpus.reduce((s, g) => s + g.power, 0) + 68 + 6 * noise('otherw', t, 60);

    const runnable = cores.reduce((s, v) => s + v, 0) / 100;
    const load = {
      min1: r2(runnable * (1 + 0.15 * noise('l1', t, 30))),
      min5: r2(runnable * (0.95 + 0.1 * noise('l5', t, 300))),
      min15: r2(runnable * (0.9 + 0.1 * noise('l15', t, 900))),
    };

    // Rare, short packet loss on the WAN target.
    const lossy = noise('loss', t, 600) > 0.93;
    const ping = {
      '1.1.1.1': { ms: 11 + 4 * wander('pwan', t, 600, 4) + (lossy ? 25 : 0), loss: lossy ? 0.2 : 0 },
      '192.168.1.1': { ms: 0.3 + 0.25 * wander('plan', t, 600, 4), loss: 0 },
    };
    return { t, d, training, backup, cores, cpu, memUsed, swapUsed, gpus, netIn, netOut, disk, pkg, coreTemps, fans, cpuW, dramW, totalW, load, ping };
  }

  // ---- live endpoints -----------------------------------------------------
  const now = () => Date.now() / 1000;
  const iso = t => new Date(t * 1000).toISOString();

  // One anchored storage story: upload 600 GiB, delete 240 GiB, then prune
  // the snapshots retaining those deleted files. Refreshes replay the same story.
  function storageSpace(t) {
    const hours = (t - ALARM_ANCHOR) / 3600;
    const uploaded = Math.round(600 * GiB * clamp((hours + 18) / 4, 0, 1));
    const deleted = Math.round(240 * GiB * clamp(hours + 8, 0, 1));
    const pruned = clamp(hours + 4, 0, 1);
    const referenced = 3.2e12 + uploaded - deleted;
    const snapshots = 12 * GiB + Math.round(deleted * (1 - pruned));
    const children = [
      { id: 'demo-fs:tank/library', name: 'tank/library', mountpoint: '/tank/library',
        used_bytes: referenced + snapshots, referenced_bytes: referenced, usedbysnapshots_bytes: snapshots },
      { id: 'demo-fs:tank/archive', name: 'tank/archive', mountpoint: null,
        used_bytes: 420 * GiB, referenced_bytes: 400 * GiB, usedbysnapshots_bytes: 20 * GiB },
    ];
    // The unmounted parent includes both children; it is not another allocation
    // to add to them. Pool allocation also includes a small metadata overhead.
    const parent = { id: 'demo-fs:tank', name: 'tank', mountpoint: null,
      used_bytes: GiB + children.reduce((sum, d) => sum + d.used_bytes, 0),
      referenced_bytes: GiB, usedbysnapshots_bytes: 0 };
    const size = 7.9e12, used = parent.used_bytes + 8 * GiB, free = size - used;
    return { size, used, free,
      datasets: [parent, ...children].map(d => ({ ...d, pool: 'tank', available_bytes: free })) };
  }

  function fsRows(t) {
    const zfs = storageSpace(t);
    return FILESYSTEMS.map((f, i) => {
      // /mnt/storage grows slowly (with a daily ripple of downloads); the others barely move.
      const dataset = f.fs === 'zfs' ? zfs.datasets.find(d => d.name === f.device) : null;
      const used = dataset ? dataset.referenced_bytes
        : f.used * (1 + (i === 1 ? 0.002 * noise('grow', t, 86400) : 0.0005 * noise('grow' + i, t, 3600)));
      const inodesUsed = Math.round(f.inodes * (0.03 + 0.01 * i));
      return {
        device_name: f.fs === 'zfs' ? f.device : '/dev/' + f.device, fs_type: f.fs, mnt_point: f.mnt,
        id: 'demo-fs:' + f.device, name: f.mnt, identity_scope: 'hardware', mounts: [f.mnt],
        read_mbps: f.fs === 'zfs' ? r2(2 + noise('zfs-read', t, 45)) : null,
        write_mbps: f.fs === 'zfs' ? r2(4 + noise('zfs-write', t, 45)) : null,
        io_status: f.fs === 'zfs' ? 'ok' : 'unsupported',
        size: f.size, used, free: f.size - used, percent: r1(used / f.size * 100),
        inodes_used: f.inodes ? inodesUsed : null, inodes_percent: f.inodes ? r1(inodesUsed / f.inodes * 100) : null, key: 'mnt_point',
        ...(dataset ? { size: null, percent: null, free: dataset.available_bytes, pool: 'tank', io_basis: 'zfs_objset_bytes',
          dataset_used_bytes: dataset.used_bytes, usedbysnapshots_bytes: dataset.usedbysnapshots_bytes } : {}),
      };
    });
  }

  function diskioRows(s) {
    const MB = 1e6;
    const rate = name => {
      if (s.disk[name]) return s.disk[name];
      if (name === 'nvme0n1') return s.disk['nvme0n1p2'];
      if (name === 'sdc') return s.disk['sdc1'];
      if (name === 'sdd') return [2 + s.netIn / 10, 4 + s.netOut / 10];
      if (name === 'sda' || name === 'sdb') return [s.disk.md0[0] / 2, s.disk.md0[1]];   // RAID1: reads split, writes mirrored
      return [0, 0];
    };
    return DISKIO.map(name => {
      const [r, w] = rate(name);
      return { disk_name: name, read_bytes_rate_per_sec: Math.round(r * MB), write_bytes_rate_per_sec: Math.round(w * MB), key: 'disk_name' };
    });
  }

  function deviceDiskIO(s) {
    const leaves = new Set(['nvme0n1', 'sda', 'sdb', 'sdc', 'sdd']);
    const drives = diskioRows(s).filter(d => leaves.has(d.disk_name)).map(d => ({
      id: 'demo:' + d.disk_name, identity_scope: 'hardware', device: d.disk_name, name: d.disk_name,
      read_mbps: d.read_bytes_rate_per_sec / 1e6, write_mbps: d.write_bytes_rate_per_sec / 1e6,
    }));
    const read = drives.reduce((sum, d) => sum + d.read_mbps, 0);
    const write = drives.reduce((sum, d) => sum + d.write_mbps, 0);
    return { accounting_basis: 'whole_devices_v1', status: 'ok', issues: [], rate_capped: [], drives,
      read_mbps: read, write_mbps: write, known_read_mbps: read, known_write_mbps: write,
      read_complete: true, write_complete: true };
  }

  function poolSummary(t) {
    const created = Math.floor(t / 3600) * 3600;
    const space = storageSpace(t);
    return { status: 'ok', observed_at: t, capacity_status: 'ok', datasets_status: 'ok',
      pools: [{ name: 'tank', id: 'zpool:demo-tank', state: 'ONLINE', size_bytes: space.size,
        used_bytes: space.used, free_bytes: space.free, percent: r1(space.used / space.size * 100), capacity_severity: 'ok', errors: 0, data_errors: 0,
        scan: { function: 'SCRUB', state: 'FINISHED', end_time: t - 86400 } }],
      snapshots: [{ dataset: 'tank/library', pattern: 'autosnap_*', status: 'ok',
        latest: 'tank/library@autosnap_' + iso(created), created_at: created, age_seconds: t - created,
        max_age_hours: 2, grace_minutes: 15 }],
      datasets: space.datasets,
    };
  }

  function storageHealth(t) {
    const s = state(t);
    const alarms = demoAlarmState();
    const health = {
      status: 'ok', age_sec: Math.round(t % 900), detail: null,
      alarms: alarms.active.map(a => a.text), alarm_items: alarms.active,
      alarm_reviewed: alarms.reviewed,
      sensor_alarms: [], sensor_alarm_items: [], sensor_alarm_held: alarms.held,
      sensor_status: 'ok',
      info: [], zfs: poolSummary(t),
      drives: [
        { device: 'sdd', kind: 'HDD', model: 'Demo ZFS disk', size_bytes: 8e12, serial: 'ZFS-DEMO', passed: true, temperature_c: 35, holds: ['ZFS pool tank'], zfs_pools: ['tank'] },
        { device: 'nvme0n1', kind: 'SSD', model: 'Samsung SSD 980 PRO 2TB', size_bytes: 2.0e12, serial: 'S6B0NX0T000000', passed: true,
          temperature_c: Math.round(38 + 0.1 * s.cpu + 2 * noise('nvt', t, 600)), holds: ['nvme0n1p1 -> /boot/efi', 'nvme0n1p2 -> /'] },
        { device: 'sda', kind: 'HDD', model: 'WDC WD80EFZZ-68BTXN0', size_bytes: 8.0e12, serial: 'WD-CA0000AA', passed: true,
          temperature_c: Math.round(36 + 2 * noise('sdat', t, 1800)), holds: ['md0 -> /mnt/storage'] },
        { device: 'sdb', kind: 'HDD', model: 'WDC WD80EFZZ-68BTXN0', size_bytes: 8.0e12, serial: 'WD-CA0000AB', passed: true,
          temperature_c: Math.round(37 + 2 * noise('sdbt', t, 1800)), holds: ['md0 -> /mnt/storage'] },
        // The warm one: sits in the drive cage behind the GPUs.
        { device: 'sdc', kind: 'HDD', model: 'ST4000VN006-3CW104', size_bytes: 4.0e12, serial: 'ZW600000', passed: true,
          temperature_c: Math.round(49 + 3 * noise('sdct', t, 1800)), holds: ['sdc1 -> /mnt/backup'] },
      ],
      md: [{ name: 'md0', level: 'raid1', array_state: 'clean', degraded: 0, sync_action: 'idle',
        members: [{ name: 'sda', state: ['in_sync'], errors: 0 }, { name: 'sdb', state: ['in_sync'], errors: 0 }] }],
      edac: { uptime_seconds: Math.round(t - BOOT), ce_total: 0, ue_total: 0 },
      backup: { timer: 'restic-backup.timer', age_hours: (t - lastBackupEnd(t)) / 3600 },
    };
    const poweredOn = { sdd: 9120, nvme0n1: 14650, sda: 41200, sdb: 41190, sdc: 56430 };
    health.physical_drives = health.drives.map(d => ({ ...d, id: 'demo:' + d.device, name: d.device,
      observed_at: Math.floor(t / 900) * 900,
      smart_observed_at: Math.floor(t / 900) * 900, smart_retained: false,
      ...(d.kind === 'HDD' ? { power_mode: 'ACTIVE or IDLE',
        start_stop_count: 120 + Math.floor(t / 86400), power_cycle_count: 37,
        load_cycle_count: 800 + Math.floor(t / 3600) } : {}),
      ...(d.device === 'sdc' && Math.floor(t / 3600) % 3 !== 0 ? {
        standby: true, power_mode: 'STANDBY', smart_retained: true, temperature_c: null,
        smart_observed_at: Math.floor(t / 10800) * 10800,
      } : {}),
      identity_scope: 'hardware', health_status: 'ok', power_on_hours: poweredOn[d.device] + Math.floor((t - BOOT) / 3600),
      self_tests: { status: 'ok', last_long: { result: 'passed' }, last_successful_long: { result: 'passed' },
        age_powered_hours: 72, age_basis: 'power_on_hours_lower_bound', completed_at: null, max_days: 8, overdue: false },
    }));
    return health;
  }

  function voltageReadings(t) {
    const s = state(t);
    return { 'CPU Vcore': Math.round((0.92 + s.cpu / 100 * 0.35) * 1000) / 1000,
      '+12 V': Math.round((12.08 + 0.04 * noise('v12', t, 30)) * 1000) / 1000,
      '+5 V': Math.round((5.02 + 0.02 * noise('v5', t, 30)) * 1000) / 1000,
      '+3.3 V': Math.round((3.31 + 0.01 * noise('v33', t, 30)) * 1000) / 1000 };
  }

  function sensorsSnapshot(t) {
    const s = state(t);
    return {
      status: 'ok', age_sec: Math.round(t % 60), detail: null, alarms: [],
      temps: [
        { label: 'Inlet Temp', value: Math.round(23 + 2 * noise('inlet', t, 3600)) },
        { label: 'Exhaust Temp', value: Math.round(30 + 0.08 * s.totalW) },
      ],
      fans: Object.entries(s.fans).map(([label, value]) => ({ label, value })),
      power: [
        { label: 'Pwr Consumption', value: Math.round(s.totalW), reading: `${Math.round(s.totalW)} Watts`, entity: 'bmc', unit: 'W', total: true },
        { label: 'CPU 0', value: r1(s.cpuW), reading: `${r1(s.cpuW)} Watts`, entity: 'rapl', unit: 'W', total: false },
        { label: 'DRAM 0', value: r1(s.dramW), reading: `${r1(s.dramW)} Watts`, entity: 'rapl', unit: 'W', total: false },
        { label: 'PSU1 Current', value: r1(s.totalW / 230), reading: `${r1(s.totalW / 230)} Amps`, entity: 'bmc', unit: 'A', total: false },
      ],
      gpus: GPUS.map((g, i) => ({ index: i, mem_c: null, limits: { max_op: g.maxOp, slowdown: g.slowdown, mem_max_op: null } })),
    };
  }

  function processList(t) {
    const s = state(t);
    return PROCS.map(p => {
      let cpu = p.cpu * (0.6 + 0.8 * noise('pc' + p.pid, t, 20));
      if (p.gpuWork) cpu = s.training ? 4 + 3 * noise('pct', t, 10) : 0.1;
      if (p.backup) cpu = s.backup ? 5 + noise('pcb', t, 5) : 0;
      const rss = p.rss * GiB * (p.gpuWork && !s.training ? 0.1 : 1);
      if (p.backup && !s.backup) return null;
      return {
        pid: p.pid, name: p.name, path: p.path, username: p.user, status: cpu > 3 ? 'R' : 'S',
        cpu_percent: r1(cpu), memory_percent: r2(rss / MEM_TOTAL * 100), memory_info: { rss: Math.round(rss), vms: Math.round(rss * 3) },
        num_threads: p.thr, cpu_times: { user: Math.round((t - BOOT) * p.cpu / 100 * THREADS * 0.7), system: Math.round((t - BOOT) * p.cpu / 100 * THREADS * 0.2) },
      };
    }).filter(Boolean);
  }

  function gpuProcesses(t) {
    const s = state(t);
    return PROCS.filter(p => p.gpu && (!p.gpuWork || s.training)).map(p => {
      const [idx, mib] = p.gpu, g = s.gpus[idx];
      const util = p.gpuWork ? g.util : g.util > 10 ? r1(g.util * (p.name === 'ollama' ? 0.8 : 0.2)) : null;
      return { pid: p.pid, name: p.name, process_name: p.path.split(' ')[0], path: p.path, gpu_index: idx, gpu_memory_mib: mib,
        gpu_util_percent: util, gpu_mem_util_percent: util == null ? null : Math.round(util * 0.6) };
    });
  }

  function networkProcesses(t) {
    const s = state(t);
    const rows = [
      { pid: 1554, name: 'syncthing', sent_kbps: 40 * noise('nsy', t, 30), recv_kbps: 900 * noise('nsyr', t, 30) ** 2 },
      { pid: 1873, name: 'jellyfin', sent_kbps: 2400 * noise('njf', t, 120) ** 2, recv_kbps: 12 * noise('njfr', t, 30) },
      { pid: 905, name: 'tailscaled', sent_kbps: 6 + 20 * noise('nts', t, 30), recv_kbps: 4 + 15 * noise('ntsr', t, 30) },
      { pid: 1302, name: 'nginx', sent_kbps: 30 * noise('nng', t, 30), recv_kbps: 3 * noise('nngr', t, 30) },
    ];
    if (s.backup) rows.push({ pid: 3317, name: 'restic', sent_kbps: s.netOut * 1000, recv_kbps: 20 });
    return rows.map(r => ({ ...r, sent_kbps: r1(r.sent_kbps), recv_kbps: r1(r.recv_kbps) }));
  }

  function diskProcesses(t) {
    const s = state(t);
    const rows = [
      { pid: 1022, name: 'postgres', read_kbps: 80 * noise('dpg', t, 30), write_kbps: 300 * noise('dpgw', t, 30) },
      { pid: 1554, name: 'syncthing', read_kbps: 600 * noise('dsy', t, 30) ** 3, write_kbps: 200 * noise('dsyw', t, 30) ** 2 },
      { pid: 1201, name: 'glances', read_kbps: 0, write_kbps: 4 * noise('dgl', t, 30) },
    ];
    if (s.training) rows.push({ pid: 48211, name: 'python3', read_kbps: s.disk['nvme0n1p2'][0] * 1000, write_kbps: 50 });
    if (s.backup) rows.push({ pid: 3317, name: 'restic', read_kbps: s.disk.md0[0] * 1000, write_kbps: s.disk.sdc1[1] * 1000 });
    return rows.map(r => ({ ...r, read_kbps: r1(r.read_kbps), write_kbps: r1(r.write_kbps) }));
  }

  function uptimeText(t) {
    const sec = Math.floor(t - BOOT), days = Math.floor(sec / 86400), rest = sec % 86400;
    const hh = Math.floor(rest / 3600), mm = String(Math.floor(rest % 3600 / 60)).padStart(2, '0'), ss = String(rest % 60).padStart(2, '0');
    return `${days} days, ${hh}:${mm}:${ss}`;
  }

  // ---- history ------------------------------------------------------------
  const RECORD_INTERVAL = 600, SAMPLE_COUNT = 5, SAMPLE_DURATION = 10, HISTORY_DAYS = 30;
  const stats = v => ({ avg: r2(v.reduce((a, b) => a + b, 0) / v.length), min: r2(Math.min(...v)), max: r2(Math.max(...v)) });
  const median = v => { const s = [...v].sort((a, b) => a - b), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };

  // One record as the recorder (python/horatio/history.py) writes it, from a burst of samples ending at t.
  // The demo uses explicit synthetic channels with the production record shape.
  function demoReading(source, metric, label, value, unit, extra = {}) {
    return { id: JSON.stringify(['sensor-v1', source, metric, 'demo:' + label, '', unit]),
      source, metric, label, value, unit, identity_scope: 'source', kind: 'sensor', role: 'reading', ...extra };
  }
  function demoSource(metric, label) {
    if (/^GPU /.test(label)) return 'nvidia';
    if (metric === 'fans' || /^(Inlet|Exhaust|Pwr) /.test(label)) return 'bmc';
    if (metric === 'power') return 'rapl';
    return /^(sd[a-z]|nvme)/.test(label) ? 'smart' : 'hwmon';
  }
  function demoHistorySensors(record) {
    const meta = {}, output = { ...record, sensor_schema: 1 };
    for (const metric of ['temps', 'fans', 'power', 'voltage']) {
      output[metric] = {}; meta[metric] = {};
      const entries = [...Object.entries(record[metric] || {}).map(([label, value]) => [label, value, metric === 'temps' ? 'C' : metric === 'power' ? 'W' : metric === 'voltage' ? 'V' : 'RPM']),
        ...(metric === 'fans' ? Object.entries(record.gpu_fans || {}).map(([label, value]) => [label, value, '%']) : [])];
      for (const [label, value, unit] of entries) {
        const row = demoReading(demoSource(metric, label), metric, label, value, unit,
          { kind: /^Core \d+$/.test(label) ? 'cpu_core' : /^GPU \d+$/.test(label) && metric === 'temps' ? 'gpu_core' : 'sensor',
            role: metric === 'power' && label === 'Pwr Consumption' ? 'total' : 'reading' });
        const { id, value: reading, metric: _, ...descriptor } = row;
        output[metric][id] = reading; meta[metric][id] = descriptor;
        if (row.role === 'total') output.power_total = id;
      }
    }
    delete output.gpu_fans;
    output.sensor_meta = meta;
    output.power_totals = output.power_total ? [output.power_total] : [];
    return output;
  }
  function demoDescriptors(path, data) {
    if (path === '/4/sensors') return data.map(r => ({ ...r, measurement: demoReading('hwmon', r.type === 'voltage' ? 'voltage' : 'temps', r.label, r.value, r.unit || 'C',
      { warning: r.warning, critical: r.critical, kind: /^Core \d+$/.test(r.label) ? 'cpu_core' : 'sensor' }) }));
    if (path === '/gpu-info') return data.map(g => ({ ...g, measurements: [
      demoReading('nvidia', 'temps', `GPU ${g.index}`, g.temperature, 'C', { kind: 'gpu_core', gpu_index: g.index, warning: 80, critical: 90 }),
      demoReading('nvidia', 'fans', `GPU ${g.index} fan`, g.fan_percent, '%'),
      demoReading('nvidia', 'power', `GPU ${g.index}`, g.power_draw, 'W'),
    ] }));
    if (path === '/sensors') return { ...data, measurements: ['temps', 'fans', 'power'].flatMap(metric => (data[metric] || [])
      .filter(r => metric !== 'power' || r.unit === 'W').map(r => demoReading(r.entity === 'rapl' ? 'rapl' : 'bmc', metric, r.label, r.value,
        metric === 'temps' ? 'C' : metric === 'fans' ? 'RPM' : 'W', { role: r.total ? 'total' : 'reading' }))) };
    if (path === '/storage-health') return { ...data, measurements: data.drives.map(d => demoReading('smart', 'temps', d.device, d.temperature_c, 'C', { kind: 'drive', warning: 50, critical: 60 })) };
    return data;
  }

  function historyRecord(t) {
    const burst = [];
    for (let i = SAMPLE_COUNT - 1; i >= 0; i--) burst.push(state(t - i * SAMPLE_DURATION / SAMPLE_COUNT));
    const s = burst[burst.length - 1];
    const coreAvgs = s.cores.map((_, i) => burst.reduce((a, b) => a + b.cores[i], 0) / burst.length);
    const freqs = burst.flatMap(b => b.cores.map(c => 1400 + 32 * c));
    const fs = fsRows(t);
    const temps = {};
    s.coreTemps.forEach((v, i) => { temps['Core ' + i] = v; });
    temps['Package id 0'] = Math.round(s.pkg);
    s.gpus.forEach((g, i) => { temps['GPU ' + i] = g.temp; });
    sensorsSnapshot(t).temps.forEach(r => { temps[r.label] = r.value; });
    storageHealth(t).drives.forEach(d => { temps[d.device] = d.temperature_c; });
    const ping = {};
    for (const addr of PING_TARGETS) {
      const v = burst.map(b => b.ping[addr].ms), loss = s.ping[addr].loss;
      ping[addr] = { ...stats(v), loss };
    }
    const io = burst.map(deviceDiskIO);
    return demoHistorySensors({
      timestamp: iso(t),
      duration_sec: SAMPLE_DURATION,
      cpu: stats(burst.map(b => b.cpu)),
      cpu_cores: { min: r2(Math.min(...coreAvgs)), median: r2(median(coreAvgs)), max: r2(Math.max(...coreAvgs)) },
      cpu_freq: { min: r1(Math.min(...freqs)), median: r1(median(freqs)), avg: r1(freqs.reduce((a, b) => a + b, 0) / freqs.length), max: r1(Math.max(...freqs)), min_mhz: 800, max_mhz: 4900 },
      memory: { used_gb: r2(s.memUsed / GiB), total_gb: r2(MEM_TOTAL / GiB), percent: r1(s.memUsed / MEM_TOTAL * 100) },
      swap: { used_gb: r2(s.swapUsed / GiB), total_gb: r2(SWAP_TOTAL / GiB), percent: r1(s.swapUsed / SWAP_TOTAL * 100) },
      network: {
        accounting_basis: 'physical_interfaces_v1',
        in_mbps: stats(burst.map(b => b.netIn)), out_mbps: stats(burst.map(b => b.netOut)),
        interfaces: networkIO(s).interfaces.map((row, i) => ({
          interface: row.interface, name: row.name, counted: row.counted,
          in_mbps: stats(burst.map(b => networkIO(b).interfaces[i].in_mbps)),
          out_mbps: stats(burst.map(b => networkIO(b).interfaces[i].out_mbps)),
        })),
      },
      disk_io: {
        accounting_basis: 'whole_devices_v1', samples: burst.length, topology_changed: false, issues: [],
        read_complete: true, write_complete: true, read_samples: burst.length, write_samples: burst.length,
        read_mbps: stats(io.map(b => b.read_mbps)), write_mbps: stats(io.map(b => b.write_mbps)),
        known_read_mbps: stats(io.map(b => b.read_mbps)), known_write_mbps: stats(io.map(b => b.write_mbps)),
        drives: io[0].drives.map(d => ({
          id: d.id, identity_scope: d.identity_scope, name: d.name, device: d.device,
          read_mbps: stats(io.map(b => b.drives.find(x => x.id === d.id).read_mbps)),
          write_mbps: stats(io.map(b => b.drives.find(x => x.id === d.id).write_mbps)),
          read_samples: burst.length, write_samples: burst.length,
        })),
      },
      physical_drives: storageHealth(t).physical_drives.map(d => ({ ...d,
        read_mbps: stats(io.map(b => b.drives.find(x => x.id === d.id).read_mbps)),
        write_mbps: stats(io.map(b => b.drives.find(x => x.id === d.id).write_mbps)),
      })),
      filesystems: fs,
      zfs: poolSummary(t),
      rate_caps: { network_mbps: 1250, disk_io_mbps: 15000 },
      drives: fs.map(f => ({ mount: f.mnt_point, used_gb: r2(f.used / GiB), total_gb: f.size == null ? null : r2(f.size / GiB), percent: f.percent, inodes_percent: f.inodes_percent, inodes_used: f.inodes_used })),
      gpus: s.gpus.map((g, i) => ({ id: `gpu:demo:${i}`, index: i, name: GPUS[i].name, util_percent: g.util, mem_used_gb: r2(g.memMiB / 1024), mem_total_gb: r2(GPUS[i].memMiB / 1024), mem_percent: g.memPct, throttle_sw_thermal_s: 0, throttle_hw_thermal_s: 0 })),
      fans: s.fans,
      voltage: voltageReadings(t),
      gpu_fans: Object.fromEntries(s.gpus.map((g, i) => [`GPU ${i} fan`, g.fanPercent])),
      temps,
      power: { 'Pwr Consumption': Math.round(s.totalW), 'CPU 0': r1(s.cpuW), 'DRAM 0': r1(s.dramW), ...Object.fromEntries(s.gpus.map((g, i) => ['GPU ' + i, g.power])) },
      load: s.load,
      processes: historyProcesses(t),
      plugin_cards: pluginHistoryBlock(t),
      containers: containerSnapshot(t),
      ping,
    });
  }

  function historyProcesses(t) {
    const gpuByPid = new Map(gpuProcesses(t).map(g => [g.pid, g]));
    const disk = new Map(diskProcesses(t).map(d => [d.pid, d]));
    return processList(t).slice(0, 10).map(p => {
      const g = gpuByPid.get(p.pid), dk = disk.get(p.pid);
      const row = { pid: p.pid, ppid: 1, create_time: BOOT + 60, name: p.name, user: p.username, status: p.status,
        cpu_percent: p.cpu_percent, rss_mb: r1(p.memory_info.rss / 1024 ** 2), threads: p.num_threads };
      if (dk) { row.disk_read_kbps = dk.read_kbps; row.disk_write_kbps = dk.write_kbps; }
      if (g) { row.gpu_mem_mib = g.gpu_memory_mib; row.gpus = [g.gpu_index]; if (g.gpu_util_percent) row.gpu_util_percent = g.gpu_util_percent; }
      return row;
    });
  }

  // Records are built once per grid slot and kept: a 30-day window is ~4300 of them.
  const recordCache = new Map();
  function recordsBetween(from, to) {
    const out = [];
    const first = Math.max(Math.ceil(from / RECORD_INTERVAL), Math.ceil((now() - HISTORY_DAYS * 86400) / RECORD_INTERVAL));
    for (let slot = first; slot * RECORD_INTERVAL <= to; slot++) {
      let rec = recordCache.get(slot);
      if (!rec) { rec = historyRecord(slot * RECORD_INTERVAL); recordCache.set(slot, rec); }
      if (slot * RECORD_INTERVAL > from) out.push(rec);
    }
    return out;
  }

  const SIDE_FIELDS = ['processes', 'temps', 'plugin_cards', 'containers'];
  function history(query, field) {
    const t = now();
    // Clamped like the server's history.max_hours (CONFIG.history below).
    const hours = clamp(Number(query.get('hours')) || 24, 0.1, 24 * HISTORY_DAYS);
    const cutoff = t - hours * 3600;
    const since = query.get('since') ? Date.parse(query.get('since')) / 1000 : null;
    const records = recordsBetween(since != null && since > cutoff ? since : cutoff, t);
    const body = { count: records.length, skipped_lines: 0, truncated: false, cutoff, now: t };
    if (field) {
      body.field = field;
      body.records = records.map(r => ({ timestamp: r.timestamp, [field]: r[field],
        ...(field === 'temps' ? { sensor_schema: r.sensor_schema, sensor_meta: { temps: r.sensor_meta.temps } } : {}) }));
    } else {
      body.records = records.map(r => {
        const slim = { ...r };
        SIDE_FIELDS.forEach(k => delete slim[k]);
        slim.sensor_meta = Object.fromEntries(Object.entries(r.sensor_meta).filter(([key]) => !SIDE_FIELDS.includes(key)));
        return slim;
      });
      const last = Math.floor(t / RECORD_INTERVAL) * RECORD_INTERVAL;
      body.recording = { last_success: iso(last), last_error: null, interval_sec: RECORD_INTERVAL, stale: false };
    }
    return body;
  }

  const HISTORY_SETTINGS = {
    record_interval: RECORD_INTERVAL, sample_duration: SAMPLE_DURATION, sample_count: SAMPLE_COUNT,
    min_record_interval: 60, ping_enabled: true, processes_enabled: true, process_count: 10,
  };

  // ---- service checks (http_targets) ---------------------------------------
  const SERVICES = [
    { name: 'photos', url: 'https://photos.demo.invalid/api/server/ping' },
    { name: 'files', url: 'https://files.demo.invalid/' },
    // Checked and charted, but its outages raise no alarm.
    { name: 'docs site', url: 'http://docs.demo.invalid:8000/', alarm: false },
  ];
  const SERVICES_INTERVAL = 60;
  // Whether service i passed the check at epoch second t: photos is down for 40
  // minutes at 03:00 UTC every third day, the docs site drops about one check
  // in 500, files never fails.
  function serviceUp(i, t) {
    if (i === 0) return !(Math.floor(t / 86400) % 3 === 0 && t % 86400 >= 10800 && t % 86400 < 13200);
    if (i === 2) return (Math.floor(t / SERVICES_INTERVAL) * 2654435761) % 4294967296 / 4294967296 >= 0.002;
    return true;
  }
  function containerSnapshot(t) {
    const fetched = Math.floor(t / 15) * 15;
    const rows = ['photos', 'files', 'database'].map((name, i) => {
      // A daily recreation keeps same-name instances separate in history.
      const id = Math.floor(t / 86400).toString(16).padStart(8, '0') + (i + 1).toString(16).repeat(56);
      return { id: 'docker:' + id, container_id: id, engine: 'docker', name,
        state: 'running', health: i === 2 ? 'none' : 'healthy',
        cpu_percent: (i + 1) * 12 * noise('container' + name, fetched, 30),
        memory_bytes: (i + 1) * 180 * 1048576, memory_limit_bytes: 2147483648,
        rx_bytes_s: 120000 * (i + 1), tx_bytes_s: 80000 * (i + 1),
        read_bytes_s: i === 2 ? 0 : 1500000, write_bytes_s: 24000 };
    });
    return { enabled: true, status: 'ok', metrics_status: 'ok', fetched_at: fetched, age_sec: t - fetched, rows,
      expected: rows.slice(0, 2).map(row => ({ id: row.name, engine: row.engine, name: row.name,
        container_id: row.container_id, outcome: 'satisfied', reason: 'running' })) };
  }

  function servicesSnapshot(t) {
    const last = Math.floor(t / SERVICES_INTERVAL) * SERVICES_INTERVAL;
    return { interval: SERVICES_INTERVAL, now: t, targets: SERVICES.map((s, i) => {
      const uptime = {};
      for (const hours of [1, 24, 168]) {
        let up = 0, checks = 0;
        for (let at = last; at > t - hours * 3600; at -= SERVICES_INTERVAL) { checks++; up += serviceUp(i, at); }
        uptime[hours] = { up, checks };
      }
      const ok = serviceUp(i, last);
      // The first failed check of the current outage, looking back at most a week like the server.
      let downSince = null;
      for (let at = last; !ok && at > t - 168 * 3600 && !serviceUp(i, at); at -= SERVICES_INTERVAL) downSince = at;
      return { ...s, alarm: s.alarm !== false, ok, status: ok ? 200 : null, ms: ok ? 20 + 15 * i + Math.round(8 * noise('svc' + i, t, 60)) : null,
               error: ok ? null : 'ConnectError', checked: new Date(last * 1000).toISOString(), down_since: downSince, uptime };
    }) };
  }
  // One coherent fixture supplies the current concerns, recorded history and
  // review notes. Service outages remain in services history, as on the server.
  const alarmTime = offset => ALARM_ANCHOR + offset;
  const alarmISO = at => new Date(at * 1000).toISOString();
  const fanAlarm = offset => ({ source: 'dashboard', key: 'fan/@platform/nct6775/fan1',
    text: 'CPU fan: 250 RPM below minimum 500 RPM', value: 250, since: alarmTime(offset) });
  const gpuAlarm = { source: 'sensors', key: 'gpu/pci/0000:01:00.0/temp/core',
    text: 'GPU 0: core 88 C >= max operating 90 C - 3', value: 88, since: alarmTime(GPU_INCIDENT.offset) };
  const replacedDisk = { source: 'state', key: 'smart/WD-OLD0001/health',
    text: 'Removed disk WD-OLD0001: SMART health FAILED', since: alarmTime(-3 * 86400), initial: true };
  const uncheckedFan = { source: 'dashboard', key: 'fan/@platform/nct6775/fan4',
    text: 'Rear fan: 0 RPM below minimum 400 RPM', value: 0, since: alarmTime(-2 * 86400),
    unchecked_since: alarmTime(-26 * 3600) };
  const expiredGpu = { source: 'sensors', key: 'gpu/legacy/2/temp/core',
    text: 'Removed GPU: core temperature above limit', since: alarmTime(-40 * 86400), initial: true };
  const journalAlarm = { source: 'state', key: 'journal/demo-restic',
    text: 'journal: restic: repository temporarily unavailable (2 in 24h)',
    since: alarmTime(-9 * 3600), evidence: ['demo-journal-first', 'demo-journal-new'] };
  const selAlarm = { source: 'state', key: 'sel/hardware',
    text: 'SEL: 1 hardware events in 7d (1 total), latest: Power Supply 1 | Power Supply AC lost | Asserted',
    since: alarmTime(-2 * 86400), evidence: ['demo-sel-psu'] };
  const selReview = { timestamp: alarmTime(-11 * 3600), evidence: [...selAlarm.evidence],
    note: 'AC loss matched planned UPS maintenance. Both power supplies are online; the BMC entry remains in the event log.' };
  const ALARM_EVENTS = (() => {
    const events = [];
    const add = (event, alarm, at, extra = {}) => events.push({ ...alarm, ...extra, event, timestamp: alarmISO(at) });
    for (const { offset, duration } of FAN_INCIDENTS) {
      const fan = fanAlarm(offset);
      add('raised', fan, fan.since);
      add('cleared', fan, fan.since + duration + 90, { active_for_s: duration + 90 });
    }
    add('raised', gpuAlarm, gpuAlarm.since);
    add('cleared', gpuAlarm, gpuAlarm.since + GPU_INCIDENT.duration + 120,
      { active_for_s: GPU_INCIDENT.duration + 120 });
    add('raised', replacedDisk, replacedDisk.since);
    add('retired', replacedDisk, alarmTime(-10 * 3600), {
      unchecked_since: alarmTime(-2 * 86400),
      note: 'Replaced failed member WD-OLD0001. The md0 mirror rebuilt; both current members report in_sync. Closed the removed disk\'s alarm.' });
    const { unchecked_since, ...fan } = uncheckedFan;
    add('raised', fan, fan.since);
    add('raised', expiredGpu, expiredGpu.since);
    add('expired', expiredGpu, alarmTime(-18 * 3600), { unchecked_since: alarmTime(-31 * 86400) });
    const originalJournal = { ...journalAlarm, evidence: ['demo-journal-first'],
      text: 'journal: restic: repository temporarily unavailable (1 in 24h)' };
    add('raised', originalJournal, originalJournal.since);
    add('reviewed', originalJournal, alarmTime(-8 * 3600), {
      note: 'Repository maintenance finished; a manual backup retry succeeded. Reviewed the original journal entry.' });
    add('reopened', journalAlarm, alarmTime(-30 * 60), { reason: 'new_evidence' });
    add('raised', selAlarm, selAlarm.since);
    add('reviewed', selAlarm, selReview.timestamp, { note: selReview.note });
    events.push({ source: 'dashboard', event: 'gap', timestamp: alarmISO(alarmTime(-15 * 3600)),
      from: alarmISO(alarmTime(-15 * 3600 - 600)), to: alarmISO(alarmTime(-15 * 3600)) });
    return events.sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  })();

  function demoAlarmState() {
    return { active: [{ ...journalAlarm }], held: [{ ...uncheckedFan }],
      reviewed: [{ ...selAlarm, reviewed: { ...selReview } }] };
  }

  function alarmsHistory(q, t) {
    const hours = clamp(Number(q.get('hours')) || 24, 0.1, 24 * HISTORY_DAYS);
    const cutoff = t - hours * 3600;
    return { cutoff, now: t, truncated: false, skipped: 0,
      events: ALARM_EVENTS.filter(e => Date.parse(e.timestamp) / 1000 >= cutoff && Date.parse(e.timestamp) / 1000 <= t) };
  }

  function alarmsSnapshot(t) {
    const services = servicesSnapshot(t).targets;
    const plugins = pluginCardsSnapshot(t);
    const alarms = demoAlarmState();
    return {
      schema: 1, now: t, last_known: [], persistence: {},
      notes: [...(storageHealth(t).info || []), ...(sensorsSnapshot(t).info || [])],
      sources: { state: { status: 'ok', expected: true, age_sec: Math.round(t % 900) }, sensors: { status: 'ok', expected: true, age_sec: Math.round(t % 60) },
                 dashboard: { status: 'ok' }, services: { status: 'ok', targets: services.length, alarms: services.filter(s => s.alarm).length },
                 containers: { status: 'ok', expected: true, ts: Math.floor(t / 15) * 15, age_sec: t % 15 },
                 plugin_cards: { status: 'ok', ts: Math.floor(t / 30) * 30, cards: plugins.cards.length } },
      // A down service is an alarm unless its target says "alarm": false.
      active: [...alarms.active, ...services.filter(s => s.alarm && s.ok === false).map(s => ({
        source: 'services', key: 'service/' + s.name, text: `${s.name}: down (${s.error})`, value: null, since: s.down_since, initial: null })),
        ...plugins.cards.filter(c => c.level === 'warning' || c.level === 'critical').map(c => ({
          source: 'plugin_cards', key: 'card/' + c.id, text: `${c.title}: ${c.summary || c.level}`, severity: c.level,
          value: null, since: c.level_since, initial: false }))],
      held: alarms.held,
      reviewed: alarms.reviewed,
      retirement: { supported: false, password_configured: false },
      review: { supported: false, password_configured: false },
      recent: ALARM_EVENTS.filter(e => Date.parse(e.timestamp) / 1000 <= t).slice(-50),
    };
  }
  // The server's bucket plan (services_bucket_plan in python/horatio/services.py): at most 300 buckets.
  function servicesHistory(q, t) {
    const hours = clamp(Number(q.get('hours')) || 24, 0.1, 24 * HISTORY_DAYS);
    const bucket = Math.max(1, Math.ceil(hours * 3600 / 300 / SERVICES_INTERVAL)) * SERVICES_INTERVAL;
    const count = Math.max(1, Math.ceil(hours * 3600 / bucket));
    const start = (Math.floor(t / bucket) + 1) * bucket - count * bucket;
    const targets = {};
    SERVICES.forEach((s, i) => {
      targets[s.name] = Array.from({ length: count }, (_, b) => {
        const pair = [0, 0];
        for (let at = start + b * bucket; at < start + (b + 1) * bucket && at <= t; at += SERVICES_INTERVAL) pair[serviceUp(i, at) ? 0 : 1]++;
        return pair;
      });
    });
    return { start, bucket_sec: bucket, count, cutoff: t - hours * 3600, now: t, truncated: false, targets };
  }

  // ---- plugin cards (plugin_cards) -----------------------------------------
  // Two entries as plugins/examples would print them: a NAS polled over HTTP
  // (queue, disk, a two-trace network chart, text rows; warning while the queue
  // is long) and this box's load averages (one chart, three traces).
  const PLUGIN_ENTRIES = [
    { id: 'nas', plugin: 'examples/http-json.py', title: 'NAS', interval: 60, history: true,
      options: { url: 'http://nas.demo.invalid:8080/api/status' } },
    { id: 'load', plugin: 'examples/load.sh', title: 'Load', interval: 30, history: true, args: ['6'] },
  ];
  function nasCard(t) {
    const queue = Math.round(14 * noise('nasq', t, 1800) ** 3);
    const level = queue >= 10 ? 'warning' : 'ok';
    return { id: 'nas.main', title: 'NAS', level, summary: level === 'warning' ? `Queue ${queue} jobs ≥ 10` : null,
      info: 'Queued jobs waiting for a worker on the NAS. The card warns when 10 or more are queued.',
      series: { queue: { value: queue, label: 'Queue', unit: 'jobs' },
                disk: { value: r1(62 + 0.4 * ((t / 86400) % 10)), label: 'Disk', unit: '%' },
                rx: { value: r2(40 * noise('nasrx', t, 600)), label: 'In', unit: 'MB/s' },
                tx: { value: r2(12 * noise('nastx', t, 900)), label: 'Out', unit: 'MB/s' } },
      widgets: [{ type: 'stat', series: 'queue' }, { type: 'meter', series: 'disk', max: 100 },
                { type: 'chart', title: 'Network', series: ['rx', 'tx'], min: null, max: null },
                { type: 'rows', title: null, rows: [{ label: 'Version', text: '2.4.1', level: null },
                                                    { label: 'Scrub', text: 'last finished 3 days ago', level: 'ok' }] }] };
  }
  function loadCard(t) {
    const s = state(t);
    const one = r2(s.load.min1), level = one >= 6 ? 'warning' : 'ok';
    return { id: 'load.load', title: 'Load average', level, summary: `1 min load ${one}`,
      info: 'Runnable and waiting processes, averaged over 1, 5 and 15 minutes. The card warns at a 1-minute load of 6.',
      series: { '1m': { value: one, label: '1 min', unit: '' }, '5m': { value: r2(s.load.min5), label: '5 min', unit: '' },
                '15m': { value: r2(s.load.min15), label: '15 min', unit: '' } },
      widgets: [{ type: 'stat', series: '1m' }, { type: 'stat', series: '5m' }, { type: 'stat', series: '15m' },
                { type: 'chart', title: 'Load', series: ['1m', '5m', '15m'], min: 0, max: null }] };
  }
  const PLUGIN_BUILDERS = [[PLUGIN_ENTRIES[0], nasCard], [PLUGIN_ENTRIES[1], loadCard]];
  function pluginCardsSnapshot(t) {
    const entries = {}, cards = [];
    for (const [entry, build] of PLUGIN_BUILDERS) {
      const last = Math.floor(t / entry.interval) * entry.interval;
      const card = build(last);
      const charted = card.widgets.filter(w => w.type === 'chart').flatMap(w => w.series);
      const runs = Array.from({ length: 120 }, (_, i) => last - (119 - i) * entry.interval);
      const points = { t: runs, series: {} };
      for (const key of charted) points.series[key] = runs.map(at => build(at).series[key].value);
      let since = last;
      while (since > last - 86400 && build(since - entry.interval).level === card.level) since -= entry.interval;
      entries[entry.id] = { status: 'ok', detail: null, ts: last, duration_ms: 40, failure: null };
      cards.push({ ...card, entry: entry.id, plugin: entry.plugin, interval: entry.interval, history: true, wide: false,
        status: 'ok', detail: null, ts: last, level_since: since, points });
    }
    return { schema: 1, now: t, entries, cards };
  }
  function pluginHistoryBlock(t) {
    const cards = {};
    for (const [entry, build] of PLUGIN_BUILDERS) {
      const last = Math.floor(t / entry.interval) * entry.interval;
      const { id, title, level, series } = build(last);
      cards[id] = { title, plugin: entry.plugin, observed_at: last, level, series };
    }
    return { schema: 1, cards };
  }

  // ---- routing ------------------------------------------------------------
  const CONFIG = {
    title: 'Horatio demo',
    title_emoji: '🔭 Horatio demo',
    ping_targets: PING_TARGETS.map(address => ({ address })),
    http_targets: SERVICES,
    containers: { enabled: true, check_interval: 15, expected: [{ id: 'photos', engine: 'docker', name: 'photos' }, { id: 'files', engine: 'docker', name: 'files' }] },
    plugin_cards: PLUGIN_ENTRIES,
    history: { ...HISTORY_SETTINGS, sample_count: SAMPLE_COUNT, max_hours: 24 * HISTORY_DAYS },
    limits: { network_mbps: 1250, disk_io_mbps: 15000 },
    sensor_labels: { FAN1: 'CPU fan', FAN2: 'Front intake', FAN3: 'GPU exhaust' },
    thresholds: {
      cpu_percent: 50, memory_percent: 75, gpu_util_percent: 80, gpu_memory_percent: 80, temp_celsius: 60,
      power_max_watts: 1200, power_psu_watts: 1000, power_warn_fraction: 0.8, network_mbps: 25,
      disk_percent: 80, disk_io_mbps: 200, swap_percent: 10, ping_ms: 100,
    },
  };

  const ENDPOINTS = [
    '/disk-io', '/network-io', '/4/cpu', '/4/percpu', '/4/mem', '/4/memswap', '/4/gpu', '/4/network', '/4/diskio', '/4/sensors',
    '/4/load', '/4/uptime', '/4/system', '/4/fs',
    '/cpu-info', '/gpu-info', '/ip-info', '/ping', '/gpu-processes', '/disk-processes', '/network-processes',
    '/processlist', '/history', '/history/settings', '/history/record', '/history/raw', '/history/field/temps',
    '/containers', '/history/field/containers', '/history/field/processes', '/history/field/plugin_cards', '/mail', '/storage-health', '/sensors', '/alarms', '/alarms/history', '/alarms/retire', '/alarms/review', '/services',
    '/services/history', '/plugin-cards', '/version', '/list-endpoints',
  ];

  // /network-io: the hardware interface is the total; the tunnel repeats traffic
  // that already crossed it, so it is listed but not counted.
  function networkIO(s) {
    return {
      accounting_basis: 'physical_interfaces_v1', issues: [], rate_capped: [],
      in_complete: true, out_complete: true, in_mbps: s.netIn, out_mbps: s.netOut,
      interfaces: [
        { interface: 'enp5s0', name: 'enp5s0', counted: true, in_mbps: s.netIn, out_mbps: s.netOut },
        { interface: 'tailscale0', name: 'tailscale0', counted: false,
          in_mbps: 0.002 * noise('tsr', s.t, 10), out_mbps: 0.0015 * noise('tss', s.t, 10) },
      ],
    };
  }

  // Path (after /api) -> (query, t) => body, served with status 200.
  const GET = {
    '/list-endpoints': () => ({ endpoints: ENDPOINTS, backend: 'python' }),
    '/version': () => ({ version: 'demo', build: null }),
    '/4/cpu': (q, t) => ({ total: state(t).cpu, cpucore: THREADS }),
    '/4/percpu': (q, t) => state(t).cores.map((total, cpu_number) => ({ cpu_number, total, key: 'cpu_number' })),
    '/4/mem': (q, t) => { const u = state(t).memUsed; return { total: MEM_TOTAL, used: u, free: MEM_TOTAL - u, percent: r1(u / MEM_TOTAL * 100) }; },
    '/4/memswap': (q, t) => { const u = state(t).swapUsed; return { total: SWAP_TOTAL, used: u, free: SWAP_TOTAL - u, percent: r1(u / SWAP_TOTAL * 100) }; },
    '/4/gpu': (q, t) => state(t).gpus.map((g, i) => ({ gpu_id: 'nvidia' + i, name: GPUS[i].name, proc: g.util, mem: g.memPct, temperature: g.temp, fan_speed: null, key: 'gpu_id' })),
    '/4/network': (q, t) => {
      const s = state(t);
      return [
        { interface_name: 'lo', bytes_recv_rate_per_sec: 41000, bytes_sent_rate_per_sec: 41000 },
        { interface_name: 'enp5s0', bytes_recv_rate_per_sec: Math.round(s.netIn * 1e6), bytes_sent_rate_per_sec: Math.round(s.netOut * 1e6) },
        { interface_name: 'tailscale0', bytes_recv_rate_per_sec: Math.round(2000 * noise('tsr', t, 10)), bytes_sent_rate_per_sec: Math.round(1500 * noise('tss', t, 10)) },
      ].map(r => ({ ...r, key: 'interface_name' }));
    },
    '/4/diskio': (q, t) => diskioRows(state(t)),
    '/disk-io': (q, t) => ({ ...deviceDiskIO(state(t)), observed_at: t }),
    '/network-io': (q, t) => networkIO(state(t)),
    '/4/sensors': (q, t) => {
      const s = state(t);
      return [
        ...Object.entries(voltageReadings(t)).map(([label, value]) => ({ label, value, type: 'voltage', unit: 'V' })),
        ...s.coreTemps.map((value, i) => ({ label: 'Core ' + i, type: 'temperature_core', value, warning: 80, critical: 100, unit: 'C' })),
        { label: 'Package id 0', type: 'temperature_core', value: Math.round(s.pkg), warning: 80, critical: 100, unit: 'C' },
        { label: 'Composite', type: 'temperature_core', value: storageHealth(t).drives[0].temperature_c, warning: 82, critical: 85, unit: 'C' },
      ];
    },
    '/4/load': (q, t) => ({ ...state(t).load, cpucore: THREADS }),
    '/4/uptime': (q, t) => uptimeText(t),
    '/4/system': () => ({ hostname: 'demo-box', os_name: 'Linux', linux_distro: 'Ubuntu 24.04.1 LTS', os_version: '6.8.0-48-generic', platform: '64bit', hr_name: 'Ubuntu 24.04.1 LTS 64bit' }),
    '/4/fs': (q, t) => fsRows(t),
    '/cpu-info': () => ({ model: 'AMD Ryzen 7 5800X 8-Core Processor', physical_cores: 8, logical_cores: THREADS, l3_cache: '32 MiB' }),
    '/gpu-info': (q, t) => state(t).gpus.map((g, i) => ({
      index: i, name: GPUS[i].name, utilization: g.util, temperature: g.temp, memory_used: g.memMiB, memory_total: GPUS[i].memMiB,
      power_draw: g.power, power_limit: GPUS[i].limitW, fan_percent: g.fanPercent, driver_version: '550.120', cuda_version: '12.4',
    })),
    '/ip-info': () => ({
      lan: [{ interface: 'enp5s0', ipv4: '192.168.1.20', ipv6: 'fd12:3456:789a::20' }],
      public: { ipv4: '203.0.113.42' },
      tailscale: { ipv4: '100.101.102.103' },
    }),
    '/ping': (q, t) => {
      const s = state(t), targets = {};
      // A lossy stretch drops about one live poll in five.
      for (const addr of PING_TARGETS) targets[addr] = { latency_ms: s.ping[addr].loss && noise('drop' + addr, t, 2) < 0.2 ? null : r2(s.ping[addr].ms) };
      return { targets };
    },
    '/processlist': (q, t) => processList(t),
    '/gpu-processes': (q, t) => gpuProcesses(t),
    '/network-processes': (q, t) => networkProcesses(t),
    '/disk-processes': (q, t) => diskProcesses(t),
    '/mail': (q, t) => {
      const done = Math.round(lastBackupEnd(t));
      const msgs = [
        { subject: 'Cron <root@demo-box> /usr/local/bin/prune-snapshots', date_epoch: done + 1200 },
        { subject: 'restic-backup: completed, 41.2 GiB added', date_epoch: done },
        { subject: 'smartd: weekly self-test passed on /dev/sda', date_epoch: done - 4 * 86400 + 3600 },
      ].filter(m => m.date_epoch <= t);
      return { status: 'ok', path: '/var/mail/horatio', count: msgs.length, unreadable: 0, messages: msgs };
    },
    '/storage-health': (q, t) => storageHealth(t),
    '/sensors': (q, t) => sensorsSnapshot(t),
    '/alarms': (q, t) => alarmsSnapshot(t),
    '/alarms/history': (q, t) => alarmsHistory(q, t),
    '/containers': (q, t) => containerSnapshot(t),
    '/services': (q, t) => servicesSnapshot(t),
    '/services/history': (q, t) => servicesHistory(q, t),
    '/plugin-cards': (q, t) => pluginCardsSnapshot(t),
    '/history': q => history(q, null),
    '/history/settings': () => ({ ...HISTORY_SETTINGS, password_configured: true, defaults: { ...HISTORY_SETTINGS, processes_enabled: false } }),
  };
  SIDE_FIELDS.forEach(f => { GET['/history/field/' + f] = q => history(q, f); });

  // Path (after /api) -> () => [status, body].
  const POST = {
    '/history/record': () => [200, { status: 'skipped', reason: 'demo' }],
    '/history/settings': () => [403, { error: 'This is a read-only demo: settings cannot be saved.' }],
    '/alarms/retire': () => [403, { error: 'This is a read-only demo: alarms cannot be retired.' }],
    '/alarms/review': () => [403, { error: 'This is a read-only demo: alarms cannot be reviewed.' }],
  };

  // Capture endpoints take as long as the capture would on a real box.
  const DELAY_MS = { '/network-processes': q => 1000 * clamp(Number(q.get('duration')) || 3, 1, 60),
                     '/disk-processes': q => 1000 * clamp(Number(q.get('duration')) || 1, 1, 10) };

  // Glances serves uptime as a JSON string too, so every body is JSON.
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

  function wait(ms, signal) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) return reject(new DOMException('Aborted', 'AbortError'));
      const id = setTimeout(resolve, ms);
      signal?.addEventListener('abort', () => { clearTimeout(id); reject(new DOMException('Aborted', 'AbortError')); }, { once: true });
    });
  }

  // Answer a request: [status, body]. Exposed for the test suite.
  function route(method, path, query) {
    if (path === '/config.json') return method === 'GET' ? [200, CONFIG] : [405, { error: 'Method not allowed' }];
    if (!path.startsWith('/api/')) return null;
    const sub = path.slice(4);
    if (method === 'POST') return POST[sub] ? POST[sub]() : [404, { error: 'Not found' }];
    return GET[sub] ? [200, demoDescriptors(sub, GET[sub](query, now()))] : [404, { error: 'Not found' }];
  }

  const realFetch = globalThis.fetch && globalThis.fetch.bind(globalThis);
  globalThis.fetch = async function (input, init = {}) {
    const href = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const url = new URL(href, globalThis.location?.href || 'http://demo.invalid/');
    const method = (init.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
    const answer = route(method, url.pathname, url.searchParams);
    if (!answer) return realFetch(input, init);
    if (answer[0] === 404) console.warn('demo: no fake for', method, url.pathname);
    const delay = DELAY_MS[url.pathname.slice(4)];
    await wait(delay ? delay(url.searchParams) : 15 + 40 * Math.random(), init.signal);
    return json(answer[0], answer[1]);
  };
  globalThis.HoratioDemo = { route, ENDPOINTS };

  // A small badge so nobody mistakes the numbers for a real machine.
  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', () => {
      const badge = document.createElement('a');
      badge.href = 'https://github.com/mivanit/horatio';
      badge.textContent = 'Demo · synthetic data · GitHub ↗';
      badge.title = 'This page runs the real Horatio frontend against a fake in-browser backend.';
      Object.assign(badge.style, {
        position: 'fixed', right: '12px', bottom: '12px', zIndex: 1000, padding: '6px 10px',
        font: '12px system-ui, sans-serif', textDecoration: 'none', borderRadius: '6px',
        background: 'var(--bg-elevated)', color: 'var(--text-secondary)', border: '1px solid var(--color-accent)',
      });
      document.body.appendChild(badge);
    });
  }
})();
