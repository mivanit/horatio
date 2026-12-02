-- CGI response tests; no OpenWrt services or native modules are required.
-- Usage: lua5.1 tests/lua/test_handler.lua
package.preload["luci.jsonc"] = function()
    return {parse = function() return {} end}
end
package.preload["metrics"] = function()
    return {
        init = function() end,
        load = function() return {min1 = 0, tiny = 1e-12, negative = -0.001, invalid = 0/0} end,
        cpu = function() error("injected metric failure") end,
        mem = function() return {total = 8589934592, used = 4294967296} end,
        memswap = function() return {total = 2147483648, used = 0} end,
        fs = function() return {{mnt_point = "/mnt/data", size = 8589934592, used = 4294967296}} end,
        sensors = function() return {{type = "voltage", label = "Supply", value = 1.234}} end,
    }
end
local record_checks = {}
package.preload["history"] = function()
    return {init = function() end,
        get = function() return {records = {{voltage = {rail = 1.234, negative = -12.345}}}} end,
        get_settings = function() return {editable = false, detail = "Edit www/config.json"} end,
        maybe_record = function(scheduled) record_checks[#record_checks + 1] = scheduled end}
end

local output = {}
uhttpd = {send = function(s) output[#output + 1] = s end}
local script_dir = (arg and arg[0] or ""):match("(.*)[/\\][^/\\]*$") or "."
script_dir = script_dir .. "/../../lua"
dofile(script_dir .. "/handler.lua")
local version_file = assert(io.open(script_dir .. "/../VERSION", "r"))
local version = version_file:read("*l")
version_file:close()

local failed = 0
for _, case in ipairs({
    {"GET", "/4/load", 200, "OK", {'"invalid":null'}, {tiny = 1e-12, negative = -0.001}},
    {"GET", "/missing", 404, "Not Found"},
    {"GET", "/history/record", 405, "Method Not Allowed"},
    {"POST", "/history/settings", 501, "Not Implemented"},
    {"GET", "/history/settings", 200, "OK", {'"editable":false', 'www/config.json'}},
    {"GET", "/4/cpu", 500, "Internal Server Error"},
    -- Byte totals cross OpenWrt Lua's signed 32-bit integer boundary. These
    -- must remain exact JSON numbers for memory, swap, and storage cards.
    {"GET", "/4/mem", 200, "OK", {'"total":8589934592', '"used":4294967296'}},
    {"GET", "/4/memswap", 200, "OK", {'"total":2147483648', '"used":0'}},
    {"GET", "/4/fs", 200, "OK", {'"size":8589934592', '"used":4294967296'}},
    -- Both live and history routes preserve millivolts through HTTP encoding,
    -- written as short decimals, not 17-digit binary expansions.
    {"GET", "/4/sensors", 200, "OK", {'"type":"voltage"', '"value":1.234'}, {value = 1.234}},
    {"GET", "/history", 200, "OK", {'"voltage":', '"rail":1.234', '"negative":-12.345'}, {rail = 1.234, negative = -12.345}},
    -- Same contract as the Python backend; a router checkout has no build.
    {"GET", "/version", 200, "OK", {'"version":"' .. version .. '"', '"build":null'}},
    {"GET", "/list-endpoints", 200, "OK", {'"/version"', '"/network-io"', '"backend":"lua"', '"history_metrics"', '"drive-usage"',
        '"network-interfaces"'}},
    {"GET", "/history/tick", 200, "OK", {'"status":"ok"'}},
}) do
    output = {}
    handle_request({REQUEST_METHOD = case[1], PATH_INFO = case[2]})
    local response = table.concat(output)
    -- uhttpd accepts the status only when a space follows its three digits.
    local code, reason = response:match("^Status: (%d%d%d) ([^\r\n]+)\r\n")
    local ok = tonumber(code) == case[3] and reason == case[4]
        and response:find("Content-Type: application/json\r\n", 1, true)
    local body = response:match("\r\n\r\n(.*)") or ""
    -- A failure after the first headers must not masquerade as HTTP 200.
    ok = ok and not body:find("Status:", 1, true)
    for _, fragment in ipairs(case[5] or {}) do
        ok = ok and body:find(fragment, 1, true) ~= nil
    end
    for key, value in pairs(case[6] or {}) do
        local number = body:match('"' .. key .. '":([%d.eE+%-]+)')
        ok = ok and tonumber(number) == value
    end
    if not ok then failed = failed + 1 end
    print((ok and "PASS " or "FAIL ") .. case[1] .. " " .. case[2]
        .. " -> " .. tostring(code) .. " " .. tostring(reason))
end
-- Every request checks whether a history record is due; only cron's tick is
-- told it may take one on time (an ordinary request must not wait for sampling).
local ticks, others = 0, 0
for _, scheduled in ipairs(record_checks) do
    if scheduled then ticks = ticks + 1 else others = others + 1 end
end
local ok = ticks == 1 and others == #record_checks - 1 and #record_checks > 1
if not ok then failed = failed + 1 end
print((ok and "PASS " or "FAIL ") .. "only /history/tick records on schedule")
os.exit(failed == 0 and 0 or 1)
