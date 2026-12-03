-- CPU, rate, sensor, filesystem, ping and public IP fixtures; no native modules,
-- network, processes or file writes: every file and command is answered here.
-- Usage: lua5.1 tests/lua/test_metrics.lua
local script_dir = (arg and arg[0] or ""):match("(.*)[/\\][^/\\]*$") or "."
script_dir = script_dir .. "/../../lua"
local metrics = dofile(script_dir .. "/metrics.lua")
local real_open, real_popen, real_rename, real_remove = io.open, io.popen, os.rename, os.remove
local files, replies, http_calls = {}, {}, 0
local cache_path = "/tmp/dashboard-public-ip"
local rates_path = "/tmp/dashboard-rates"
local readable = {
    ["/proc/cpuinfo"] = true, ["/sys/devices/system/cpu/cpu0/cache/index3/size"] = true,
    [cache_path] = true, [rates_path] = true,
    ["/proc/stat"] = true, ["/proc/net/dev"] = true, ["/proc/uptime"] = true,
    ["/proc/net/route"] = true, ["/proc/loadavg"] = true,
    ["/proc/sys/kernel/hostname"] = true, ["/proc/sys/kernel/osrelease"] = true,
    ["/etc/openwrt_release"] = true, ["/etc/os-release"] = true,
}

local function reader(text)
    return {
        read = function(_, format)
            if format == "*l" then return text:match("^([^\n]*)") end
            return text
        end,
        close = function() return true end,
    }
end

io.open = function(path, mode)
    if mode == "w" then
        -- The rates file is written under a name of the writer's own, then renamed.
        assert(path == cache_path or path == rates_path .. ".42", "unexpected write: " .. path)
        files[path] = ""
        return {
            write = function(_, value) files[path] = files[path] .. value; return true end,
            close = function() return true end,
        }
    end
    assert(readable[path] or path:match("^/sys/class/thermal/") or path:match("^/sys/class/hwmon/")
        or path:match("^/sys/devices/"),
        "unexpected file: " .. path)
    return files[path] and reader(files[path]) or nil
end
os.rename = function(from, to)
    assert(from == rates_path .. ".42" and to == rates_path, "unexpected rename: " .. from)
    files[to], files[from] = files[from], nil
    return true
end
os.remove = function(path) error("unexpected remove: " .. path) end

io.popen = function(command)
    command = command:gsub("^timeout %d+ ", ""):gsub(" 2>/dev/null$", "")
    if command == "command -v timeout" then return reader("/usr/bin/timeout\n") end
    if command == "ip -j addr show" or command == "ip addr show" or command == "tailscale ip" then
        return reader("")
    end
    assert(replies[command] ~= nil, "unexpected command: " .. command)
    http_calls = http_calls + 1
    return reader(replies[command])
end
metrics.init({})

local checks = 0
local function check(condition, label, detail)
    assert(condition, detail and (label .. " (" .. detail .. ")") or label)
    checks = checks + 1
    print("PASS " .. label)
end

-- Core IDs repeat on each socket and across SMT siblings; field order varies.
local blocks = {}
for socket = 0, 1 do
    for core = 0, 1 do
        for thread = 0, 1 do
            local topology = thread == 0
                and ("physical id : " .. socket .. "\ncore id : " .. core)
                or ("core id : " .. core .. "\nphysical id : " .. socket)
            blocks[#blocks + 1] = "processor : " .. #blocks
                .. "\nmodel name : Example CPU\ncache size : 4096 KB\n" .. topology
        end
    end
end
files["/proc/cpuinfo"] = table.concat(blocks, "\n\n") -- no trailing newline
files["/sys/devices/system/cpu/cpu0/cache/index3/size"] = "32M\n"
local cpu = metrics.cpu_info()
check(cpu.physical_cores == 4 and cpu.logical_cores == 8,
    "two sockets count distinct cores and collapse SMT siblings regardless of key order")
check(cpu.model == "Example CPU" and cpu.cache_size == "4096 KB" and cpu.l3_cache == "32M",
    "CPU model and caches survive topology parsing")

files["/proc/cpuinfo"] = (table.concat(blocks, "\n\n"):gsub("physical id : %d\n?", ""))
cpu = metrics.cpu_info()
check(cpu.physical_cores == 2 and cpu.logical_cores == 8,
    "missing socket IDs retain the existing unique-core fallback")

files["/proc/cpuinfo"] = "Processor : ARM CPU\nprocessor : 0\n\nprocessor : 1\n"
cpu = metrics.cpu_info()
check(cpu.physical_cores == 2 and cpu.logical_cores == 2 and cpu.model == "ARM CPU",
    "CPUs without topology IDs fall back to logical count")
files["/proc/cpuinfo"] = nil
cpu = metrics.cpu_info()
check(cpu.physical_cores == 1 and cpu.logical_cores == 1, "missing cpuinfo keeps safe defaults")

-- BusyBox wraps long device names unless -P requests one row per filesystem.
-- Preserve the real output shapes for both commands so removing -P fails here.
local df_header = "Filesystem           Type       1024-blocks Used Available Capacity Mounted on\n"
local other_drives = "/dev/mmcblk0p1        ext4        1048576 262144 786432 25% /\n"
    .. "tmpfs                tmpfs       524288 0 524288 0% /tmp\n"
    .. "/dev/sda1            ext4        1048576 0 1048576 0% /mnt/gone\n"
replies = {
    ["df -k -T"] = df_header
        .. "/dev/mapper/encrypted-storage\n"
        .. "                     ext4        8388608 4194304 4194304 50% /mnt/data\n"
        .. other_drives,
    ["df -P -k -T"] = df_header
        .. "/dev/mapper/encrypted-storage ext4 8388608 4194304 4194304 50% /mnt/data\n"
        .. other_drives,
}
-- metrics.fs requires nixio at call time; a fake keyed by mount stands in for it.
-- Unknown mounts fail the way nixio does: nil, errno, message.
-- realpath resolves the device-mapper symlink; no process is started per row
-- (a `readlink` would be an unexpected command above).
package.loaded.nixio = {fs = {statvfs = function(mount)
    local st = ({["/mnt/data"] = {files = 1000, ffree = 750}, ["/"] = {files = 0, ffree = 0}})[mount]
    if st then return st end
    return nil, 2, "No such file or directory"
end, realpath = function(path)
    if path == "/dev/sda1" then return nil, 2, "No such file or directory" end  -- unplugged
    return ({["/dev/mapper/encrypted-storage"] = "/dev/dm-0"})[path] or path
end}}
local drives = metrics.fs()
package.loaded.nixio = nil
check(#drives == 3, "long and short device names survive df parsing; tmpfs stays excluded")
check(drives[1].device_name == "/dev/dm-0" and drives[1].mnt_point == "/mnt/data"
    and drives[1].size == 8589934592 and drives[1].used == 4294967296
    and drives[1].percent == 50 and drives[1].free == 4294967296,
    "long device retains identity, mount and exact 8 GiB capacity")
check(drives[2].device_name == "/dev/mmcblk0p1" and drives[2].mnt_point == "/",
    "short device parsing is unchanged")
check(drives[1].inodes_used == 250 and drives[1].inodes_percent == 25,
    "statvfs inode counts become inodes_used and inodes_percent")
check(drives[2].inodes_used == nil and drives[2].inodes_percent == nil,
    "a filesystem with no inode table (files == 0) reports no inode usage")
check(drives[3].mnt_point == "/mnt/gone" and drives[3].inodes_used == nil and drives[3].inodes_percent == nil,
    "a failed statvfs leaves the row without inode usage")

local function public_ip(first, dual)
    files[cache_path] = nil
    http_calls = 0
    replies = {
        ["wget -qO- -T 3 https://api.ipify.org"] = first,
        ["wget -qO- -T 3 https://api64.ipify.org"] = dual,
    }
    return metrics.ip_info().public
end

local public = public_ip("", "203.0.113.8\n")
check(public.ipv4 == "203.0.113.8" and public.ipv6 == nil and public.error == nil,
    "dual-stack provider supplies IPv4 when the first provider fails")
check(files[cache_path]:match(" 203%.0%.113%.8 %-\n$") ~= nil,
    "fallback IPv4 is cached in the IPv4 field")
local cached = metrics.ip_info().public
check(cached.ipv4 == public.ipv4 and cached.ipv6 == nil and http_calls == 2,
    "cached IPv4 is reused without another public lookup")

public = public_ip("203.0.113.8\n", "2001:db8::8\n")
check(public.ipv4 == "203.0.113.8" and public.ipv6 == "2001:db8::8",
    "dual-stack lookup retains both actual address families")
public = public_ip("203.0.113.8", "203.0.113.9")
check(public.ipv4 == "203.0.113.8" and public.ipv6 == nil,
    "a second IPv4 address does not become IPv6 or overwrite the first")
public = public_ip("", "2001:db8::8")
check(public.ipv4 == nil and public.ipv6 == "2001:db8::8",
    "IPv6-only lookup remains IPv6")
public = public_ip("", "")
check(public.ipv4 == nil and public.ipv6 == nil and public.error == "lookup failed",
    "both providers failing still reports failure")

-- Rates: measured from the previous request's counters, with no wait inside the
-- request. `sleeps` counts the 1 s windows; the fake sleep is what moves time on.
local sleeps, on_sleep = 0, nil
local globbed = {}
local realpaths = {}
local symlinks = {}
package.loaded.nixio = {
    nanosleep = function(seconds)
        assert(seconds == 1, "window length")
        sleeps = sleeps + 1
        if on_sleep then on_sleep() end
    end,
    getpid = function() return 42 end,
    fs = {glob = function(pattern)
        local list, i = globbed[pattern], 0
        if not list and (pattern == "/sys/class/hwmon/hwmon*/in*_input" or pattern == "/sys/class/hwmon/hwmon*/device/in*_input") then list = {} end
        assert(list, "unexpected glob: " .. pattern)
        return function() i = i + 1; return list[i] end, #list
    end, realpath = function(path) return realpaths[path] end,
    readlink = function(path) return symlinks[path] end},
}
local function counters(uptime, busy, idle, rx, tx)
    files["/proc/uptime"] = string.format("%.2f 0.00\n", uptime)
    files["/proc/stat"] = string.format(
        "cpu  %d 0 0 %d 0 0 0\ncpu0 %d 0 0 %d 0 0 0\ncpu1 0 0 0 %d 0 0 0\nintr 7 8\n",
        busy, idle, busy, math.floor(idle / 2), idle - math.floor(idle / 2))
    files["/proc/net/dev"] = "Inter-|   Receive\n face |bytes\n"
        .. "    lo: 5 0 0 0 0 0 0 0 5 0 0 0 0 0 0 0\n"
        .. string.format("  eth0: %d 0 0 0 0 0 0 0 %d 0 0 0 0 0 0 0\n", rx, tx)
end

counters(100, 1000, 9000, 0, 0)
on_sleep = function() counters(101, 1050, 9050, 3000, 500) end
local cpu_rate = metrics.cpu()
check(sleeps == 1 and cpu_rate.total == 50, "the first request measures one 1 s window",
    "sleeps=" .. sleeps .. " total=" .. tostring(cpu_rate.total))
check(files[rates_path] ~= nil and files[rates_path]:match("\nend\n$") ~= nil,
    "the measurement is stored for the requests that follow")
local cores, net = metrics.percpu(), metrics.network()
check(sleeps == 1 and #cores == 2 and cores[1].cpu_number == 0 and cores[1].total == 66.7
    and cores[2].total == 0, "per-core rates of the same poll reuse it without waiting")
check(#net == 1 and net[1].interface_name == "eth0" and net[1].bytes_recv_rate_per_sec == 3000
    and net[1].bytes_sent_rate_per_sec == 500, "network rates of the same poll reuse it; lo is left out")

on_sleep = function() error("a poll with recent counters must not wait") end
counters(103, 1150, 9150, 7000, 1500)
cpu_rate = metrics.cpu()
check(cpu_rate.total == 50, "the next poll measures from the stored counters to now")
net = metrics.network()
check(net[1].bytes_recv_rate_per_sec == 2000 and net[1].bytes_sent_rate_per_sec == 500,
    "network rates divide by the time between polls (2 s), not by a fixed window")
counters(103.3, 1200, 9200, 7000, 1500)
check(metrics.cpu().total == 50 and metrics.network()[1].bytes_recv_rate_per_sec == 2000,
    "a request moments later gets the stored rates, not a window too short to mean much")
counters(133, 2650, 10650, 67000, 16500)
net = metrics.network()
check(metrics.cpu().total == 50 and net[1].bytes_recv_rate_per_sec == 2000
    and net[1].bytes_sent_rate_per_sec == 500, "the UI's slowest poll (30 s) is measured without waiting too")

local function falls_back(label)
    local before = sleeps
    local total = metrics.cpu().total
    check(sleeps == before + 1 and total == 25, label, "sleeps=" .. (sleeps - before) .. " total=" .. tostring(total))
end
counters(200, 5000, 20000, 9000, 9000)   -- the dashboard was closed for a while
on_sleep = function() counters(201, 5025, 20075, 9000, 9000) end
falls_back("counters older than the limit are not measured against")
counters(5, 10, 40, 0, 0)                 -- rebooted: uptime and counters start over
on_sleep = function() counters(6, 35, 115, 0, 0) end
falls_back("a reboot (uptime behind the stored time) starts a new window")
counters(8, 20, 80, 0, 0)                 -- counters behind the stored ones
on_sleep = function() counters(9, 45, 155, 0, 0) end
falls_back("counters that went backwards start a new window")
files[rates_path] = files[rates_path]:gsub("end\n$", "")
counters(11, 100, 300, 0, 0)
on_sleep = function() counters(12, 125, 375, 0, 0) end
falls_back("a half-written rates file reads as missing")
local before = sleeps
counters(13, 200, 600, 0, 0)
on_sleep = function() counters(14, 225, 675, 0, 0) end
check(metrics.sample().cpu.total == 25 and sleeps == before + 1,
    "a history sample always measures its own 1 s window")
on_sleep = nil

-- Network accounting. A router forwards: a download arrives on the WAN port and
-- leaves through the bridge and a radio, and the switch's CPU port (eth0)
-- repeats its LAN ports, so only the default-route interface is the total.
-- Counters and routes are a real router's, 14 s apart (2026-11-28).
local router_counters = {
    {"lo", 19480407, 19480407, 19480407, 19480407},
    {"eth0", 15447446517, 265817586647, 15447491243, 265817646939},
    {"eth1", 228916178890, 20204726185, 228916765451, 20205002362},
    {"lan2", 724118578, 5382857223, 724131366, 5382892657},
    {"lan3", 9716992231, 148151311814, 9717007954, 148151321969},
    {"lan4", 4740170856, 109729924670, 4740186255, 109729936071},
    {"lan5", 0, 0, 0, 0},
    {"lan1", 0, 0, 0, 0},
    {"br-lan", 19039158368, 226759395175, 19039421547, 226759977791},
    {"phy0-ap0", 13418015431, 2990112227, 13418015809, 2990114504},
    {"phy1-ap0", 89456189212, 60107119113, 89456452773, 60107685710},
}
local function router_dev(later)
    local lines = {"Inter-|   Receive\n face |bytes\n"}
    for _, c in ipairs(router_counters) do
        lines[#lines + 1] = string.format("%8s: %.0f 1 0 0 0 0 0 0 %.0f 1 0 0 0 0 0 0\n",
            c[1], later and c[4] or c[2], later and c[5] or c[3])
    end
    return table.concat(lines)
end
-- The kernel pads every /proc/net/route line with spaces to 127 characters
-- (by hand: Lua 5.1's string.format refuses a width above 99).
local function padded(line) return line .. string.rep(" ", 127 - #line) .. "\n" end
local function route_table(routes)
    local text = padded("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT")
    for _, r in ipairs(routes) do
        text = text .. padded(string.format("%s\t%s\t%s\t%s\t0\t0\t%d\t%s\t0\t0\t0",
            r[1], r[2], r[3], r[4], r[5], r[6]))
    end
    return text
end
local lan_routes = {{"br-lan", "0001A8C0", "00000000", "0001", 0, "00FFFFFF"},
    {"eth1", "0001A8C0", "00000000", "0001", 0, "00FFFFFF"}}
local function with_default(...)
    local routes = {...}
    for _, r in ipairs(lan_routes) do routes[#routes + 1] = r end
    return route_table(routes)
end
local function counted_names(result)
    local names = {}
    for _, i in ipairs(result.interfaces) do
        if i.counted then names[#names + 1] = i.interface end
    end
    return table.concat(names, ",")
end
local function close_to(a, b) return a ~= nil and math.abs(a - b) < 1e-7 end

counters(1000, 300, 900, 0, 0)
files["/proc/net/dev"] = router_dev(false)
on_sleep = function()
    counters(1014, 325, 975, 0, 0)
    files["/proc/net/dev"] = router_dev(true)
end
local router_rows = metrics.sample().network
on_sleep = nil
files["/proc/net/route"] = with_default({"eth1", "00000000", "FE01A8C0", "0003", 0, "00000000"})
local accounted = metrics.network_io(router_rows)
local every_in, every_out = 0, 0
for _, i in ipairs(accounted.interfaces) do
    every_in, every_out = every_in + i.in_mbps, every_out + i.out_mbps
end
check(accounted.accounting_basis == "default_route_v1" and #accounted.interfaces == 10
    and counted_names(accounted) == "eth1", "the default-route interface alone is counted; lo is not listed",
    counted_names(accounted))
check(close_to(accounted.in_mbps, 586561 / 14 / 1e6) and close_to(accounted.out_mbps, 276177 / 14 / 1e6)
    and accounted.in_complete and accounted.out_complete and #accounted.issues == 0,
    "the total is the WAN port's traffic", tostring(accounted.in_mbps) .. " / " .. tostring(accounted.out_mbps))
check(every_in > 2 * accounted.in_mbps and every_out > 5 * accounted.out_mbps,
    "adding every interface, as before, counted the same bytes two to five times over")

for label, routes in pairs({["no default route"] = route_table(lan_routes), ["no route table"] = false}) do
    files["/proc/net/route"] = routes or nil
    local down = metrics.network_io(router_rows)
    check(counted_names(down) == "" and down.in_mbps == nil and down.out_mbps == nil
        and down.in_complete == false and down.issues[1] == "No default-route interface to count; set network_io.include"
        and #down.interfaces == 10, label .. ": the total is unavailable, never a sum of every interface")
end
files["/proc/net/route"] = with_default({"eth1", "00000000", "FE01A8C0", "0003", 20, "00000000"},
    {"phy1-ap0", "00000000", "0101A8C0", "0003", 10, "00000000"},
    {"eth0", "00000000", "0101A8C0", "0002", 0, "00000000"})
check(counted_names(metrics.network_io(router_rows)) == "phy1-ap0",
    "of several default routes the lowest metric wins; a route that is not up is ignored")
check(metrics.network_io({}).issues[1] == "Network readings unavailable", "no rows is a failed reading")
local live_rates = metrics.rates
metrics.rates = function() return {network = router_rows} end
check(counted_names(metrics.network_io()) == "phy1-ap0", "without rows the live rates are accounted")
metrics.rates = live_rates

-- A WAN whose counters start over (pppoe-wan reconnecting) has no rate for that
-- window: the total is unknown (a gap in history), not a 0 that looks real.
files["/proc/net/route"] = with_default({"eth1", "00000000", "FE01A8C0", "0003", 0, "00000000"})
counters(2000, 300, 900, 0, 0)
files["/proc/net/dev"] = router_dev(true)
on_sleep = function()
    counters(2001, 325, 975, 0, 0)
    files["/proc/net/dev"] = router_dev(false)
end
local reset = metrics.network_io(metrics.sample().network)
on_sleep = nil
check(counted_names(reset) == "eth1" and reset.in_mbps == nil and reset.out_mbps == nil
    and reset.in_complete == false and reset.interfaces[1].in_mbps == nil,
    "counters that went backwards leave the total unknown, not 0")
-- The live path stores that in the rates file for the requests of the same poll.
files[rates_path] = nil
counters(3000, 400, 1000, 0, 0)
files["/proc/net/dev"] = router_dev(true)
on_sleep = function()
    counters(3001, 425, 1075, 0, 0)
    files["/proc/net/dev"] = router_dev(true)
end
check(metrics.network_io().in_complete, "a steady WAN has a total")
on_sleep = function() error("a poll with recent counters must not wait") end
counters(3003, 450, 1150, 0, 0)
files["/proc/net/dev"] = router_dev(false)
check(metrics.network_io().in_complete == false, "a reset between polls leaves the total unknown")
counters(3003.2, 450, 1150, 0, 0)
files["/proc/net/dev"] = router_dev(false)
check(metrics.network_io().in_complete == false and files[rates_path]:match(" unknown\n") ~= nil,
    "the stored rates keep the unknown, for the other requests of that poll")
on_sleep = nil
files["/proc/net/route"] = nil

metrics.init({network_io = {include = {"lan*", "phy?-ap0"}, exclude = {"lan3"}, labels = {eth1 = "WAN"}}})
local chosen = metrics.network_io(router_rows)
check(counted_names(chosen) == "lan2,lan4,lan5,lan1,phy0-ap0,phy1-ap0" and chosen.interfaces[2].name == "WAN"
    and chosen.interfaces[2].counted == false,
    "network_io.include replaces the default route; exclude wins; labels rename", counted_names(chosen))
metrics.init({network_io = {include = {"br-lan"}}})
check(counted_names(metrics.network_io(router_rows)) == "br-lan", "a name is matched literally, not as a Lua pattern")
metrics.init({network_io = {include = {"wan"}}})
local unmatched = metrics.network_io(router_rows)
check(unmatched.in_mbps == nil and unmatched.issues[1] == "No interface matches network_io.include",
    "an include that matches nothing leaves the total unavailable")
metrics.init({network_io = {exclude = {"eth1"}}})
files["/proc/net/route"] = with_default({"eth1", "00000000", "FE01A8C0", "0003", 0, "00000000"})
local excluded = metrics.network_io(router_rows)
check(counted_names(excluded) == "" and excluded.in_mbps == nil
    and excluded.issues[1] == "No default-route interface to count; set network_io.include",
    "excluding the default-route interface counts nothing, and the issue does not claim there is no route")
metrics.init({})
files["/proc/net/route"] = nil

-- Sensors and system info are read from /sys and /proc, with no `ls` or `uname`.
replies = {}
globbed = {
    ["/sys/class/thermal/thermal_zone*"] = {"/sys/class/thermal/thermal_zone1", "/sys/class/thermal/thermal_zone0"},
    ["/sys/class/hwmon/hwmon*/temp*_input"] = {
        "/sys/class/hwmon/hwmon1/temp2_input", "/sys/class/hwmon/hwmon0/temp1_input",
        "/sys/class/hwmon/hwmon1/temp1_input"},
}
files["/sys/class/thermal/thermal_zone0/temp"] = "41500\n"
files["/sys/class/thermal/thermal_zone0/type"] = "cpu-thermal\n"
files["/sys/class/thermal/thermal_zone1/temp"] = "0\n"   -- an unpopulated zone
files["/sys/class/hwmon/hwmon0/temp1_input"] = "52000\n"
files["/sys/class/hwmon/hwmon0/name"] = "mt7915_phy0\n"
files["/sys/class/hwmon/hwmon1/temp1_input"] = "38250\n"
files["/sys/class/hwmon/hwmon1/temp1_label"] = "board\n"
local sensors = metrics.sensors()
check(#sensors == 3 and sensors[1].label == "cpu-thermal" and sensors[1].value == 41.5
    and sensors[2].label == "mt7915_phy0 1" and sensors[2].value == 52
    and sensors[3].label == "board" and sensors[3].value == 38.3,
    "thermal zones and hwmon inputs are listed in order, labelled, unread ones skipped")

-- Repeated hardware labels must not overwrite one another in history. Neither
-- hwmon probe indices nor NVMe controller indices are durable identities.
local function drive_sensor(index, device, value)
    local path = "/sys/class/hwmon/hwmon" .. index
    files[path .. "/temp1_input"] = tostring(value) .. "\n"
    files[path .. "/temp1_label"] = "Composite\n"
    realpaths[path .. "/device"] = device
    return path .. "/temp1_input"
end
local first = drive_sensor(0, "/sys/devices/pci0000:00/0000:01:00.0/nvme/nvme0", 41000)
local second = drive_sensor(1, "/sys/devices/pci0000:00/0000:02:00.0/nvme/nvme1", 42000)
globbed = {["/sys/class/thermal/thermal_zone*"] = {},
    ["/sys/class/hwmon/hwmon*/temp*_input"] = {second, first}}
sensors = metrics.sensors()
local first_key, second_key = sensors[1].key, sensors[2].key
check(first_key ~= second_key and not first_key:find("hwmon0", 1, true)
    and not first_key:find("nvme0", 1, true), "same-label NVMe sensors have distinct physical series keys")
globbed["/sys/class/hwmon/hwmon*/temp*_input"] = {second}
check(metrics.sensors()[1].key == second_key, "removing the first device does not rename the remaining series")
first = drive_sensor(8, "/sys/devices/pci0000:00/0000:01:00.0/nvme/nvme7", 43000)
second = drive_sensor(3, "/sys/devices/pci0000:00/0000:02:00.0/nvme/nvme2", 44000)
globbed["/sys/class/hwmon/hwmon*/temp*_input"] = {first, second}
sensors = metrics.sensors()
check(sensors[1].key == second_key and sensors[2].key == first_key,
    "changing both hwmon and NVMe enumeration preserves physical series keys")
realpaths = {}
sensors = metrics.sensors()
check(#sensors == 2 and sensors[1].key == false and sensors[2].key == false,
    "unidentified duplicates stay visible without inventing history identities")

-- Other bus counters change independently of hwmon. Exercise the collected
-- reading, including its history key, through the same sysfs interface.
local function sensor_key(device)
    globbed["/sys/class/hwmon/hwmon*/temp*_input"] = {drive_sensor(42, device, 43000)}
    local reading = metrics.sensors()[1]
    check(reading.label == "Composite" and reading.value == 43,
        "physical identity changes retain the live reading")
    return reading.key
end
local usb_controller = "/sys/devices/pci0000:00/0000:00:14.0"
local function usb_sensor(bus, port, interface, hid, version)
    local hub = usb_controller .. "/usb" .. bus
    files[hub .. "/version"] = version and (version .. "\n") or nil
    return hub .. "/" .. bus .. "-" .. port .. "/" .. bus .. "-" .. port
        .. ":1." .. interface .. "/0003:1B1C:0C20." .. hid
end
local usb_key = sensor_key(usb_sensor(1, "2.3", 0, "0001", "2.00"))
check(type(usb_key) == "string" and usb_key:find("usb2.00/port-2.3/port-2.3:1.0/0003:1b1c:0c20/temp1", 1, true),
    "USB identities retain hub version, physical ports, interface and HID model")
check(sensor_key(usb_sensor(7, "2.3", 0, "001F", "2.00")) == usb_key,
    "USB bus and HID allocation changes preserve temperature history")
check(sensor_key(usb_sensor(7, "2.4", 0, "0020", "2.00")) ~= usb_key,
    "different USB ports remain distinct")
check(sensor_key(usb_sensor(7, "2.3", 1, "0021", "2.00")) ~= usb_key,
    "different USB interfaces remain distinct")
check(sensor_key(usb_sensor(8, "2.3", 0, "0022", "3.00")) ~= usb_key,
    "USB2 and USB3 root hubs remain distinct")
check(sensor_key(usb_sensor(8, "2.3", 0, "0022", nil)) == false,
    "a missing USB hub identity omits history even for a unique label")

local i2c_controller = "/sys/devices/platform/i2c-controller"
local function i2c_bus(bus, adapter)
    local path = i2c_controller .. "/i2c-" .. bus
    files[path .. "/name"] = adapter and (adapter .. "\n") or nil
    globbed[i2c_controller .. "/i2c-*"] = {path}
    return path
end
local bus = i2c_bus(2, "SMBus controller")
local i2c_key = sensor_key(bus .. "/2-004c")
check(type(i2c_key) == "string" and i2c_key:find("i2c-SMBus%20controller/address-004c/temp1", 1, true),
    "I2C identities use the adapter name and device address")
bus = i2c_bus(9, "SMBus controller")
check(sensor_key(bus .. "/9-004c") == i2c_key, "I2C bus renumbering preserves temperature history")
check(sensor_key(bus .. "/9-004d") ~= i2c_key, "I2C device addresses remain distinct")
check(sensor_key(i2c_bus(9, "Another controller") .. "/9-004c") ~= i2c_key,
    "different I2C adapters remain distinct")
check(sensor_key(i2c_bus(9, nil) .. "/9-004c") == false,
    "an unreadable I2C adapter identity never falls back to a unique label")
check(sensor_key(i2c_bus(9, "i2c-9-mux (chan_id 0)") .. "/9-004c") == false,
    "an I2C adapter name containing a probe counter is not a history identity")
bus = i2c_bus(9, "SMBus controller")
local sibling = i2c_controller .. "/i2c-10"
files[sibling .. "/name"] = "SMBus controller\n"
globbed[i2c_controller .. "/i2c-*"] = {bus, sibling}
check(sensor_key(bus .. "/9-004c") == false,
    "same-name sibling I2C adapters are ambiguous even with one readable sensor")

local function mux_sensor(upstream, downstream, channel)
    local mux = i2c_bus(upstream, "SMBus controller") .. "/" .. upstream .. "-0070"
    local child = mux .. "/i2c-" .. downstream
    symlinks[child .. "/mux_device"] = ".."
    realpaths[child .. "/mux_device"] = mux
    local link = mux .. "/channel-" .. channel
    realpaths[link] = child
    globbed[mux .. "/channel-*"] = {link}
    return child .. "/" .. downstream .. "-004c", child, mux
end
local mux_device = mux_sensor(2, 17, 0)
local mux_key = sensor_key(mux_device)
check(type(mux_key) == "string" and mux_key:find("address-0070/channel-0/address-004c/temp1", 1, true),
    "I2C mux identity follows the upstream device and channel")
check(sensor_key(mux_sensor(9, 28, 0)) == mux_key,
    "both upstream and downstream I2C buses may renumber without splitting history")
check(sensor_key(mux_sensor(9, 29, 1)) ~= mux_key,
    "identical addresses on different mux channels remain distinct")
local device, child, mux = mux_sensor(9, 28, 0)
globbed[mux .. "/channel-*"] = {}
check(sensor_key(device) == false, "a missing mux channel mapping omits only history")
globbed[mux .. "/channel-*"] = {mux .. "/channel-0", mux .. "/channel-1"}
realpaths[mux .. "/channel-1"] = child
check(sensor_key(device) == false, "duplicate mux channel mappings are not guessed")
realpaths[child .. "/mux_device"] = nil
check(sensor_key(device) == false, "a broken mux link does not fall back to its adapter label")

do
    local hw = "/sys/class/hwmon/hwmon80"
    files[hw .. "/name"] = "board"
    realpaths[hw .. "/device"] = "/sys/devices/pci0000:00/0000:01:00.0"
    local inputs = {}
    for i, value in ipairs({1234, -12000, 0, 3300}) do
        local input = hw .. "/in" .. (i - 1) .. "_input"
        files[input] = tostring(value)
        inputs[#inputs + 1] = input
    end
    files[hw .. "/in0_label"] = "Supply"
    files[hw .. "/in3_fault"] = "1"
    globbed = {["/sys/class/thermal/thermal_zone*"] = {}, ["/sys/class/hwmon/hwmon*/temp*_input"] = {},
        ["/sys/class/hwmon/hwmon*/in*_input"] = inputs}
    local volts = metrics.sensors()
    check(#volts == 4 and volts[1].type == "voltage" and volts[1].unit == "V" and volts[1].value == 1.234
        and volts[2].value == -12 and volts[3].value == 0 and volts[4].value == nil,
        "voltage keeps millivolt precision, signed values and zero, but not a faulty reading")
    local key = volts[1].key
    files[hw .. "/in0_label"] = "Renamed"
    check(key and metrics.sensors()[1].key == key, "voltage labels do not change physical history identity")
    -- Old drivers expose the same input under device/; a symlink alias must
    -- not turn one physical channel into two ambiguous channels.
    local alias = hw .. "/device/in0_input"
    local canonical = "/sys/devices/pci0000:00/0000:01:00.0/in0_input"
    realpaths[inputs[1]], realpaths[alias] = canonical, canonical
    files[alias] = "1234"
    globbed["/sys/class/hwmon/hwmon*/device/in*_input"] = {alias}
    check(#metrics.sensors() == 4 and metrics.sensors()[1].key == key,
        "voltage aliases do not duplicate or invalidate physical channels")
    files[hw .. "/in0_enable"] = "0"
    check(metrics.sensors()[1].value == nil and metrics.sensors()[1].key == key,
        "disabled voltage retains identity but never reports an old value")
    local moved = "/sys/class/hwmon/hwmon81"
    files[moved .. "/device/name"] = "board"
    files[moved .. "/device/in0_input"] = "2345"
    files[moved .. "/device/in0_label"] = "Another label"
    realpaths[moved .. "/device"] = realpaths[hw .. "/device"]
    globbed["/sys/class/hwmon/hwmon*/in*_input"] = {}
    globbed["/sys/class/hwmon/hwmon*/device/in*_input"] = {moved .. "/device/in0_input"}
    check(metrics.sensors()[1].key == key and metrics.sensors()[1].value == 2.345,
        "voltage history survives hwmon renumbering and old-driver attribute layout")
    realpaths[moved .. "/device"] = nil
    check(metrics.sensors()[1].key == false and metrics.sensors()[1].id == nil
        and metrics.sensors()[1].value == 2.345,
        "unidentified voltage stays visible without inventing a persistent channel")
end

globbed = {["/sys/class/thermal/thermal_zone*"] = {}, ["/sys/class/hwmon/hwmon*/temp*_input"] = {}}
check(#metrics.sensors() == 0, "a router with no sensors reports none")
package.loaded.nixio = nil

files["/proc/sys/kernel/hostname"] = "router\n"
files["/proc/sys/kernel/osrelease"] = "6.6.73\n"
files["/etc/openwrt_release"] = "DISTRIB_DESCRIPTION='OpenWrt 24.10.0'\n"
local system = metrics.system_info()
check(system.hostname == "router" and system.os_version == "6.6.73"
    and system.linux_distro == "OpenWrt 24.10.0", "system info comes from /proc and /etc alone")

-- Pings run at once, each under the timeout guard; an unsafe address is never run.
local started, read_back = {}, {}
local mock_popen = io.popen
io.popen = function(command)
    if command:match("ping") then
        assert(command:match("^timeout 5 ping %-c 1 %-W 2 "), "ping runs under the guard: " .. command)
        assert(#read_back == 0, "every ping starts before any is waited for")
        started[#started + 1] = command
        local pipe = mock_popen(command)
        local read = pipe.read
        pipe.read = function(...) read_back[#read_back + 1] = command; return read(...) end
        return pipe
    end
    return mock_popen(command)
end
replies = {
    ["ping -c 1 -W 2 192.0.2.1"] = "64 bytes from 192.0.2.1: seq=0 ttl=64 time=1.234 ms\n",
    ["ping -c 1 -W 2 gateway.example"] = "",
}
metrics.init({ping_targets = {{address = "192.0.2.1"}, {address = "gateway.example"}, {address = "-c 9; reboot"}}})
local pings = metrics.ping()
check(#started == 2 and #read_back == 2, "one ping per safe target, all started together")
check(pings.targets["192.0.2.1"].latency_ms == 1.23 and pings.targets["gateway.example"].error == "timeout"
    and pings.targets["-c 9; reboot"] == nil, "replies map to latency, silence to a timeout")
metrics.init({})
check(metrics.ping().disabled == true, "no targets configured disables ping")

-- Uptime reads like the Linux backend's (Glances: a Python timedelta), days included.
for seconds, text in pairs({[0] = "0:00:00", [72843.7] = "20:14:03", [86400] = "1 day, 0:00:00",
                            [159243] = "1 day, 20:14:03", [173100] = "2 days, 0:05:00"}) do
    files["/proc/uptime"] = string.format("%.2f 0.00\n", seconds)
    check(metrics.uptime() == text, "uptime " .. seconds .. " s", metrics.uptime())
end
files["/proc/uptime"] = nil
check(metrics.uptime() == "unknown", "no /proc/uptime")

-- What could not be read is left out, never a 0 the dashboard would show as real.
files["/proc/loadavg"] = nil
local load = metrics.load()
check(load.min1 == nil and load.min5 == nil and load.min15 == nil and load.cpucore == 2,
    "an unreadable /proc/loadavg is no load, not 0; the core count is still read")
files["/proc/loadavg"] = "0.50 0.40 0.30 1/100 123\n"
load = metrics.load()
check(load.min1 == 0.5 and load.min5 == 0.4 and load.min15 == 0.3, "a readable load is reported as read")
local stat = files["/proc/stat"]
files["/proc/stat"] = nil
load = metrics.load()
check(load.cpucore == nil, "no /proc/stat is an unknown core count, not 1")
on_sleep = function() end
local unread = metrics.sample()
check(unread.cpu.total == nil and #unread.cpu.cores == 0, "an unreadable /proc/stat is no CPU reading, not 0% busy")
files["/proc/stat"] = stat

io.open, io.popen, os.rename, os.remove = real_open, real_popen, real_rename, real_remove
print("All " .. checks .. " metrics checks passed")
