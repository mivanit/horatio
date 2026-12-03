-- Simple JSONL history recording, every RECORD_INTERVAL (config
-- history.record_interval). A cron job requests /api/history/tick every 5 minutes
-- (see install.sh) and the tick that finds a record due takes it, so sampling
-- does not hold up a dashboard request. Without cron, records piggyback on
-- ordinary API requests instead, a little late (see M.maybe_record).
-- No RRD dependency — snapshots metrics and appends JSON lines to a file.
--
-- uhttpd forks a child per request, so nothing in this module survives between
-- requests; the "last recorded" timestamp lives in a tmpfs file instead.

local M = {}

local config = {}
local metrics = nil

local HISTORY_FILE = "/tmp/dashboard-history.jsonl"
local LAST_RECORD_FILE = "/tmp/dashboard-last-record"  -- epoch of the last append
local RECORD_LOCK = "/tmp/dashboard-history.lock"      -- stable inode; never unlink a kernel lockfile
local RECORD_INTERVAL = 600   -- seconds between records
-- A tick records this much early: cron's minute and the previous record's
-- stamp are never exactly an interval apart, and a tick that came a second
-- short would wait for the next tick, 5 minutes on.
local TICK_SLACK = 15
-- An ordinary request records only when the ticks are this late (cron stopped,
-- or was never installed, or the interval is not a multiple of the tick's 5
-- minutes): two minutes overdue.
local PIGGYBACK_GRACE = 120
local MIN_MANUAL_INTERVAL = 60
local INITIAL_TAIL_READ = 1048576  -- 1 MiB tail window, doubled until it covers the range
-- Past this (config history.max_file_mb) the older part of the file is gzipped
-- to history-<UTC time>.jsonl.gz beside it and the file keeps its newest half.
-- Nothing is ever deleted: every record ends up in the live file or an archive.
-- 16 MiB is some months of records and a few seconds of gzip.
M.max_file_bytes = 16 * 1048576
-- Rotation runs in a detached process (start_rotation), never in the request:
-- uhttpd kills a request after its script timeout, and a file that grew under an
-- older, larger max_file_mb can take minutes to gzip. Tests set this to false to
-- rotate in the calling process.
M.rotate_in_background = true
M.max_read_bytes = 4 * 1048576  -- bound per-request parsing and response memory on routers

local function shell_quote(value)
    return "'" .. value:gsub("'", "'\\''") .. "'"
end

-- state_dir: where the tmpfs state files go (tests point it elsewhere).
function M.init(cfg, metrics_module, dashboard_dir, state_dir)
    config = cfg or {}
    metrics = metrics_module
    if state_dir then
        LAST_RECORD_FILE = state_dir .. "/dashboard-last-record"
        RECORD_LOCK = state_dir .. "/dashboard-history.lock"
    end
    local hist_cfg = config.history or {}
    -- tonumber: a quoted number works, anything else falls back to the default.
    RECORD_INTERVAL = tonumber(hist_cfg.record_interval) or 600
    M.max_file_bytes = (tonumber(hist_cfg.max_file_mb) or 16) * 1048576
    M.max_read_bytes = (tonumber(hist_cfg.max_read_mb) or 4) * 1048576
    if dashboard_dir then
        local logs_dir = dashboard_dir .. "/logs"
        os.execute("mkdir -p " .. shell_quote(logs_dir))
        HISTORY_FILE = logs_dir .. "/history.jsonl"
    end
end

local function round(n, decimals)
    local mult = 10 ^ (decimals or 2)
    return math.floor(n * mult + 0.5) / mult
end

-- Median of a non-empty list of numbers; averages the middle pair on even
-- counts, like Python's statistics.median. Sorts a copy.
local function median(list)
    local sorted = {}
    for i, v in ipairs(list) do sorted[i] = v end
    table.sort(sorted)
    local n = #sorted
    if n % 2 == 1 then return sorted[(n + 1) / 2] end
    return (sorted[n / 2] + sorted[n / 2 + 1]) / 2
end

-- Build a snapshot record from current metrics
local function build_record()
    local now = os.time()
    local record = {
        timestamp = os.date("!%Y-%m-%dT%H:%M:%S+00:00", now),
        duration_sec = 1
    }

    -- CPU and network share one 1 s sampling window
    local sample = metrics.sample()
    local cpu = sample.cpu
    if cpu.total then record.cpu = {avg = cpu.total, min = cpu.total, max = cpu.total} end
    if #cpu.cores > 0 then
        local lo, hi = cpu.cores[1], cpu.cores[1]
        for _, v in ipairs(cpu.cores) do
            if v < lo then lo = v end
            if v > hi then hi = v end
        end
        record.cpu_cores = {min = lo, median = round(median(cpu.cores), 2), max = hi}
    end

    -- Memory
    local mem = metrics.mem()
    if mem.total and mem.total > 0 then
        record.memory = {
            used_gb = round(mem.used / (1024^3), 2),
            total_gb = round(mem.total / (1024^3), 2),
            percent = mem.percent
        }
    end

    -- Swap
    local swap = metrics.memswap()
    if swap.total and swap.total > 0 then
        record.swap = {
            used_gb = round(swap.used / (1024^3), 2),
            total_gb = round(swap.total / (1024^3), 2),
            percent = swap.percent
        }
    end

    -- Network: the accounting /network-io serves (counted interfaces only in
    -- the totals). One sample, so avg, min and max are that sample.
    local net = metrics.network_io(sample.network)
    local function stats(mbps)
        if mbps == nil then return nil end  -- no rate this window: left out
        mbps = round(mbps, 2)
        return {avg = mbps, min = mbps, max = mbps}
    end
    record.network = {accounting_basis = net.accounting_basis}
    if net.in_complete then
        record.network.in_mbps, record.network.out_mbps = stats(net.in_mbps), stats(net.out_mbps)
    end
    local interfaces = {}
    for _, iface in ipairs(net.interfaces) do
        -- Uncounted interfaces only when they carried traffic.
        if iface.counted or (iface.in_mbps or 0) > 0 or (iface.out_mbps or 0) > 0 then
            interfaces[#interfaces + 1] = {
                interface = iface.interface, name = iface.name, counted = iface.counted,
                in_mbps = stats(iface.in_mbps), out_mbps = stats(iface.out_mbps)
            }
        end
    end
    -- An empty table would be written as an object, not a list: leave it out.
    if #interfaces > 0 then record.network.interfaces = interfaces end
    if #net.issues > 0 then record.network.issues = net.issues end

    -- Filesystems, in the Python record's shape (bytes). The mount point is
    -- the identity: routers' overlay and flash filesystems mostly have no UUID.
    local fs = metrics.fs()
    if #fs > 0 then
        local filesystems = {}
        for _, d in ipairs(fs) do
            filesystems[#filesystems + 1] = {
                id = "fs:mount:" .. d.mnt_point,
                mnt_point = d.mnt_point,
                used = d.used,
                free = d.free,
                size = d.size,
                percent = d.percent,
                inodes_percent = d.inodes_percent,
                inodes_used = d.inodes_used
            }
        end
        record.filesystems = filesystems
    end

    -- Temperature
    local sensors = metrics.sensors()
    if #sensors > 0 then
        local temps, voltage, voltage_labels = {}, {}, {}
        local ambiguous = false
        for _, s in ipairs(sensors) do
            if s.type == "temperature_core" then
                if s.key == false then ambiguous = true
                else temps[s.key or s.label] = s.value end
            elseif s.type == "voltage" and s.key then
                voltage[s.key] = s.value
                voltage_labels[s.key] = s.label
            end
        end
        -- Report at recording frequency, not on every live sensor request.
        if ambiguous then
            io.stderr:write("[dashboard] temperature history: some sensors lack a unique stable identity; live readings remain available\n")
        end
        if next(temps) then record.temps = temps end
        if next(voltage) then
            record.voltage = voltage
            record.voltage_labels = voltage_labels
        end
    end

    -- Load
    -- Not read, not recorded: a gap in the chart, never a 0.
    local load_data = metrics.load()
    if load_data.min1 and load_data.min5 and load_data.min15 then
        record.load = {min1 = load_data.min1, min5 = load_data.min5, min15 = load_data.min15}
    end

    -- Ping. Record an entry for every target (one ping/cycle, so loss is 0 or 1):
    -- success -> {avg,min,max,loss=0}; timeout -> {loss=1.0} (avg omitted = full
    -- outage), matching the Python backend so the loss band works on the router too.
    local ping = metrics.ping()
    if ping.targets then
        local pr = {}
        for addr, data in pairs(ping.targets) do
            if data.latency_ms then
                pr[addr] = {avg = data.latency_ms, min = data.latency_ms, max = data.latency_ms, loss = 0}
            else
                pr[addr] = {loss = 1.0}
            end
        end
        if next(pr) then record.ping = pr end
    end

    return record
end

-- os.execute's result: 0 on Lua 5.1, true on 5.2+.
local function sh(cmd)
    local r = os.execute(cmd)
    return r == true or r == 0
end

-- Open after uhttpd forks the request. POSIX locks are process-owned and are
-- released by the kernel on exit, including SIGKILL; no stale-owner reaper.
local function with_record_lock(fn)
    local nixio = require("nixio")
    local lock, code, err = nixio.open(RECORD_LOCK, "w", "600") -- same inode on every open
    if not lock then return {error = "Recording failed", detail = tostring(err or code)} end
    local acquired
    acquired, code, err = lock:lock("tlock")
    if not acquired then
        lock:close()
        if code == nixio.const.EAGAIN or code == nixio.const.EACCES then
            return {status = "skipped", reason = "busy", retry_after = 1}
        end
        return {error = "Recording failed", detail = tostring(err or code)}
    end
    local ok, result = pcall(fn)
    local closed, close_code, close_err = lock:close()
    if not ok then return {error = "Recording failed", detail = tostring(result)} end
    if not closed then
        result.warning = result.warning or "History lock close failed"
        result.detail = tostring(close_err or close_code)
    end
    return result
end

local rotate_locked

-- Append a record to the JSONL file. The caller holds RECORD_LOCK.
-- Returns ok, err, rotation_due so callers can report a failed write instead of
-- claiming success: a read-only or full filesystem must not surface as
-- {status = "ok"}. rotation_due: the file is past max_file_bytes; the caller
-- rotates after releasing the lock (rotate takes it again).
local function append_record(record)
    local jsonc = require("luci.jsonc")
    local json_line = jsonc.stringify(record)
    if not json_line then
        local err = "failed to serialize record to JSON"
        io.stderr:write("[dashboard] history append FAILED: " .. err .. "\n")
        return false, err
    end
    local f, open_err = io.open(HISTORY_FILE, "a+")
    if not f then
        local err = "cannot open " .. HISTORY_FILE .. ": " .. tostring(open_err)
        io.stderr:write("[dashboard] history append FAILED: " .. err .. "\n")
        return false, err
    end
    -- A failed/interrupted append can leave a partial final line. Preserve it,
    -- but separate the next record so that one bad line cannot swallow it.
    -- Inspect through the same locked append handle; uncertainty must not write.
    local function inspection_failed(err)
        f:close()
        return false, "cannot inspect history tail: " .. tostring(err)
    end
    local previous_size, inspect_err = f:seek("end")
    if not previous_size then return inspection_failed(inspect_err) end
    local separator = ""
    if previous_size > 0 then
        local position, seek_err = f:seek("set", previous_size - 1)
        if not position then return inspection_failed(seek_err) end
        local last, read_err = f:read(1)
        if read_err or not last or #last ~= 1 then
            return inspection_failed(read_err or "unexpected end of history file")
        end
        if last ~= "\n" then separator = "\n" end
        -- An update stream needs a seek between reading and writing.
        position, seek_err = f:seek("end")
        if not position then return inspection_failed(seek_err) end
    end
    local written, write_err = f:write(separator .. json_line .. "\n")
    local size, seek_err = f:seek("end")
    local closed, close_err = f:close()
    if not written or not size or not closed then
        return false, tostring(write_err or seek_err or close_err)
    end
    return true, nil, size > M.max_file_bytes
end

-- Every byte must arrive. EOF before n bytes and read errors are failures,
-- even if gzip can make a valid archive from the incomplete input it received.
local function copy_exact(src, out, n)
    while n > 0 do
        local chunk, read_err = src:read(math.min(n, 65536))
        if read_err then return false, read_err end
        if not chunk or chunk == "" then return false, "unexpected end of history file" end
        local written, write_err = out:write(chunk)
        if not written then return false, write_err end
        n = n - #chunk
    end
    return true
end

-- Reserve a name exclusively: two rotations in one second, or a clock reset,
-- must not overwrite an earlier archive. Only this attempt's file is removed
-- on failure; the numeric suffix is used only for existing names.
local function reserve_archive()
    local nixio = require("nixio")
    local flags = nixio.open_flags("wronly", "creat", "excl")
    local stem = HISTORY_FILE:gsub("%.jsonl$", "") .. os.date("!-%Y%m%dT%H%M%SZ")
    local suffix = 0
    while true do
        local path = stem .. (suffix == 0 and "" or "-" .. suffix) .. ".jsonl.gz"
        local f, code, err = nixio.open(path, flags, "600")
        if f then
            local closed, close_code, close_err = f:close()
            if closed then return path end
            os.remove(path)
            return nil, close_err or close_code
        end
        if code ~= nixio.const.EEXIST then return nil, err or code end
        suffix = suffix + 1
    end
end

-- Gzip everything but the newest max_file_bytes / 2 (whole lines) to an archive
-- beside the file, then atomically replace the live file with its newest part.
-- The writer lock is already held. Until rename succeeds, every failure keeps
-- the live file and removes this attempt's archive and incomplete replacement.
rotate_locked = function()
    local f, gz, out, archive
    local tmp, tmp_created = HISTORY_FILE .. ".tmp", false
    local function checked(value, err)
        if not value then error(tostring(err or "history I/O failed"), 0) end
        return value
    end
    local ok, err = pcall(function()
        f = checked(io.open(HISTORY_FILE, "rb"))
        local size = checked(f:seek("end"))
        if size <= M.max_file_bytes then return end
        checked(f:seek("set", size - math.floor(M.max_file_bytes / 2)))
        checked(f:read("*l"))
        local split = checked(f:seek())
        if split <= 0 or split >= size then return end

        -- uhttpd resets SIGPIPE in its worker. A failed gzip must become a
        -- checked write error so this attempt's files can be cleaned up.
        local nixio = require("nixio")
        local ignored, _, signal_err = nixio.signal(nixio.const.SIGPIPE, "ign")
        checked(ignored, signal_err)
        archive = checked(reserve_archive())
        gz = checked(io.popen("gzip > " .. shell_quote(archive), "w"))
        checked(f:seek("set", 0))
        checked(copy_exact(f, gz, split))
        checked(gz:flush())
        local pipe = gz
        gz = nil
        checked(pipe:close())
        checked(sh("gzip -t " .. shell_quote(archive) .. " 2>/dev/null"), "archive verification failed")

        out = checked(io.open(tmp, "wb"))
        tmp_created = true
        checked(copy_exact(f, out, size - split))
        checked(out:flush())
        local tail = out
        out = nil
        checked(tail:close())
        local source = f
        f = nil
        checked(source:close())
        -- The archive and the new file reach the flash before the rename can:
        -- a power cut must not keep the rename and lose what it points at.
        -- Bounded where timeout exists: this runs under the record lock, and a
        -- hung mount elsewhere on the router must not hold it forever.
        sh("if command -v timeout >/dev/null 2>&1; then timeout 30 sync; else sync; fi")
        checked(os.rename(tmp, HISTORY_FILE))
        tmp_created = false
    end)
    for _, handle in pairs({f, gz, out}) do
        local closed, close_err = handle:close()
        if not closed and ok then ok, err = false, close_err end
    end
    if not ok then
        if archive then os.remove(archive) end
        if tmp_created then os.remove(tmp) end
    end
    return ok, err
end

-- Rotate under RECORD_LOCK, waiting for it: a recording request holds it for
-- seconds at most. Recorders that find it held meanwhile skip as busy and record
-- on a later tick, so a long rotation delays records but cannot lose one.
local function rotate()
    local nixio = require("nixio")
    local lock, code, err = nixio.open(RECORD_LOCK, "w", "600")
    if not lock then return false, tostring(err or code) end
    local acquired
    acquired, code, err = lock:lock("lock")
    if not acquired then
        lock:close()
        return false, tostring(err or code)
    end
    local ok, rotated, rotation_err = pcall(rotate_locked)
    lock:close()
    if not ok then return false, tostring(rotated) end
    return rotated, rotation_err
end

local function log(message)
    os.execute("logger -t dashboard " .. shell_quote(message) .. " 2>/dev/null")
end

-- Run rotate() in a detached grandchild of this request's process: setsid and a
-- second fork leave it to init, so neither the request's end nor uhttpd's
-- timeout stops it, and its stdio goes to /dev/null so the response is not held
-- open. Called without RECORD_LOCK held (a POSIX lock is not inherited, and an
-- inherited descriptor closed in the child would not matter, but none is open).
-- Returns false only when the process could not be started.
local function start_rotation()
    local nixio = require("nixio")
    io.stdout:flush(); io.stderr:flush()  -- an exiting child must not repeat buffered output
    local pid, code, err = nixio.fork()
    if not pid then return false, tostring(err or code) end
    if pid == 0 then
        nixio.setsid()
        local worker = nixio.fork()
        if worker == 0 then
            local null = nixio.open("/dev/null", "r+")
            if null then
                nixio.dup(null, nixio.stdin)
                nixio.dup(null, nixio.stdout)
                nixio.dup(null, nixio.stderr)
                null:close()
            end
            local ok, rotated, rotation_err = pcall(rotate)
            if not (ok and rotated) then
                log("history rotation FAILED: " .. tostring(ok and rotation_err or rotated)
                    .. " (history is intact; it is retried after the next record)")
            end
            os.exit(ok and rotated and 0 or 1)
        end
        os.exit(worker and 0 or 1)
    end
    local _, state, status = nixio.waitpid(pid)
    if state ~= "exited" or status ~= 0 then return false, "could not start the rotation process" end
    return true
end

local function read_last_record_time()
    local f = io.open(LAST_RECORD_FILE, "r")
    if not f then return 0 end
    local line = f:read("*l")
    f:close()
    local epoch = line and line:match("^%d+")
    return epoch and tonumber(epoch) or 0
end

local function write_last_record_time(now)
    -- The writer lock covers this replacement. A full tmpfs must neither erase
    -- the previous valid stamp nor silently disable the recording interval.
    local tmp = LAST_RECORD_FILE .. ".tmp"
    local f, err = io.open(tmp, "w")
    if not f then return false, err end
    local written, write_err = f:write(now .. "\n")
    local flushed, flush_err = f:flush()
    local closed, close_err = f:close()
    if not written or not flushed or not closed then
        os.remove(tmp)
        return false, write_err or flush_err or close_err
    end
    local renamed, rename_err = os.rename(tmp, LAST_RECORD_FILE)
    if not renamed then os.remove(tmp) end
    return renamed, rename_err
end

local function due(now, interval)
    local elapsed = now - read_last_record_time()
    return not (elapsed >= 0 and elapsed < interval)
end

-- Check the interval inside the writer lock, then retain it through the
-- append; a rotation the append made due starts after the lock is released.
-- A rotation that fails, or could not start, is a warning on a successful
-- record, and is retried after the next one. Piggyback claims still stamp
-- before sampling so a failed sample waits for the next interval; manual
-- records stamp on success.
local function record(interval, stamp_before)
    local rotation_due = false
    local result = with_record_lock(function()
        local now = os.time()
        local elapsed = now - read_last_record_time()
        if elapsed >= 0 and elapsed < interval then
            return {status = "skipped", reason = "rate_limited", retry_after = interval - elapsed}
        end
        if stamp_before then
            local stamped, stamp_err = write_last_record_time(now)
            if not stamped then
                return {error = "Recording failed", detail = "Cannot save recording time: " .. tostring(stamp_err)}
            end
        end
        local snapshot = build_record()
        local written, write_err
        written, write_err, rotation_due = append_record(snapshot)
        if not written then return {error = "Recording failed", detail = write_err} end
        local stamped, stamp_err = true, nil
        if not stamp_before then stamped, stamp_err = write_last_record_time(now) end
        local result = {status = "ok", record = snapshot}
        if not stamped then
            result.warning = (result.warning and result.warning .. "; " or "") .. "History timestamp update failed"
            result.detail = (result.detail and result.detail .. "; " or "") .. tostring(stamp_err)
            io.stderr:write("[dashboard] history timestamp update FAILED: " .. tostring(stamp_err) .. "\n")
        end
        return result
    end)
    if rotation_due and result.status == "ok" then
        local rotated, rotation_err
        if M.rotate_in_background then
            rotated, rotation_err = start_rotation()
        else
            rotated, rotation_err = rotate()
        end
        if not rotated then
            local detail = tostring(rotation_err)
            result.warning = (result.warning and result.warning .. "; " or "") .. "History rotation failed"
            result.detail = (result.detail and result.detail .. "; " or "") .. detail
            io.stderr:write("[dashboard] history rotation FAILED: " .. detail .. "\n")
        end
    end
    return result
end

-- Called on every API request (handler.lua); records if one is due. The
-- request that records pays ~1 s of sampling plus the pings before it is
-- answered, so that is left to cron's tick (scheduled = true), which nobody
-- waits for; an ordinary request records only once the ticks are overdue. A
-- failed record is not retried until the next interval.
function M.maybe_record(scheduled)
    if not metrics then return end
    -- An interval under 5 minutes is finer than cron's tick can keep, so
    -- there ordinary requests record on time, as they did before the tick.
    local grace = RECORD_INTERVAL >= 300 and PIGGYBACK_GRACE or 0
    local interval = scheduled and math.max(1, RECORD_INTERVAL - TICK_SLACK)
        or RECORD_INTERVAL + grace
    if not due(os.time(), interval) then return end
    local result = record(interval, true)
    if result.error then
        io.stderr:write("[dashboard] history recording FAILED: " .. tostring(result.detail) .. "\n")
    end
end

-- POST /api/history/record (cron and manual). Rate-limited via the same
-- timestamp file.
function M.record_now()
    if not metrics then return {error = "not initialized"} end
    return record(MIN_MANUAL_INTERVAL, false)
end

-- Compute local-to-UTC offset in seconds (positive if east of UTC)
local function tz_offset()
    local now = os.time()
    return now - os.time(os.date("!*t", now))
end

-- Read history (GET /api/history?hours=N)
-- Records are appended chronologically, so read a window from the end of the
-- file and double it until the oldest record predates the cutoff, or the
-- router's read cap is reached. truncated tells the client the range is partial.
function M.get(hours)
    hours = math.max(0.1, math.min(hours or 24, 8760))
    local now = os.time()
    local cutoff = now - (hours * 3600)
    local offset = tz_offset()

    local f = io.open(HISTORY_FILE, "rb")
    if not f then return {records = {}, count = 0, skipped_lines = 0, truncated = false, cutoff = cutoff, now = now} end

    local jsonc = require("luci.jsonc")
    local size, size_err = f:seek("end")
    if not size then f:close() error(tostring(size_err)) end
    local read_size = math.min(INITIAL_TAIL_READ, M.max_read_bytes)

    while true do
        local start = math.max(0, size - read_size)
        local position, seek_err = f:seek("set", start)
        if not position then f:close() error(tostring(seek_err)) end
        local data, read_err = f:read(size - start)
        if read_err then f:close() error(tostring(read_err)) end
        data = data or ""
        if start > 0 then
            -- Drop the (likely partial) line the window starts in
            local nl = data:find("\n", 1, true)
            data = nl and data:sub(nl + 1) or ""
        end

        local records = {}
        local first_ts = nil
        local skipped = 0
        for line in data:gmatch("[^\n]+") do
            line = line:gsub("\r$", "")
            if line ~= "" then
                local ts = nil
                local record = jsonc.parse(line)
                if type(record) == "table" and type(record.timestamp) == "string" then
                    -- Parse ISO timestamp (UTC) to epoch for filtering
                    local y, mo, d, h, mi, s = record.timestamp:match(
                        "(%d+)-(%d+)-(%d+)T(%d+):(%d+):(%d+)")
                    if y then
                        -- os.time reads the fields as local time; add the offset for
                        -- the UTC epoch. isdst=false like tz_offset's os.date("!*t"):
                        -- without it a DST zone parsed every record an hour early.
                        ts = os.time({year=tonumber(y), month=tonumber(mo),
                            day=tonumber(d), hour=tonumber(h), min=tonumber(mi), sec=tonumber(s),
                            isdst=false})
                            + offset
                    end
                end
                if ts then
                    if not first_ts then first_ts = ts end
                    if ts >= cutoff then
                        records[#records + 1] = record
                    end
                else
                    -- Corrupt line: count it so the API can surface it
                    skipped = skipped + 1
                end
            end
        end

        local covered = start == 0 or (first_ts and first_ts < cutoff)
        if covered or read_size >= M.max_read_bytes then
            f:close()
            if skipped > 0 then
                io.stderr:write("[dashboard] history read: skipped " .. skipped .. " malformed lines\n")
            end
            return {records = records, count = #records, skipped_lines = skipped, truncated = not covered, cutoff = cutoff, now = now}
        end
        read_size = math.min(read_size * 2, M.max_read_bytes)
    end
end

local function history_storage()
    local fs = require("nixio").fs
    local directory, basename = HISTORY_FILE:match("^(.*)/([^/]+)$")
    local storage = {bytes = 0, files = 0}
    local entries = fs.dir(directory)
    if not entries then
        storage.error = "Cannot list history directory"
        return storage
    end
    for name in entries do
        if name == basename or name:match("^history%-.*%.jsonl%.gz$") then
            local info = fs.stat(directory .. "/" .. name)
            if info then
                storage.bytes = storage.bytes + info.size
                storage.files = storage.files + 1
            else
                storage.error = "Cannot measure all history files; retry"
            end
        end
    end
    return storage
end

function M.get_settings()
    return {
        editable = false,
        detail = "Edit www/config.json and restart the service to change recording settings.",
        record_interval = RECORD_INTERVAL,
        sample_duration = 1,
        sample_count = 1,
        min_record_interval = MIN_MANUAL_INTERVAL,
        ping_enabled = true,
        storage = history_storage(),
        defaults = {
            record_interval = RECORD_INTERVAL,
            sample_duration = 1,
            sample_count = 1,
            min_record_interval = MIN_MANUAL_INTERVAL,
            ping_enabled = true
        },
        password_configured = false
    }
end

return M
