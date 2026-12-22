-- relay_proxy.lua — forward a model request through a plan-level HTTP proxy.
--
-- relay.lua calls ngx.exec("@dshmu_relay_proxy") only when the plan has
-- proxy.url. Plans without a proxy keep the fast nginx proxy_pass path. This
-- handler uses lua-resty-http so HTTPS upstreams can be reached through an
-- HTTP CONNECT proxy, and streams response chunks (SSE-safe) instead of
-- buffering the whole answer.
local cjson = require "cjson.safe"

local function fail(status, message)
	ngx.status = status
	ngx.header["Content-Type"] = "application/json; charset=utf-8"
	ngx.say(cjson.encode({ error = message, relay = true }))
	return ngx.exit(status)
end

local ctx = ngx.ctx.relay_proxy
if type(ctx) ~= "table" then
	-- Defensive fallback: an internal redirect should preserve ngx.ctx, but if
	-- it ever does not, relay.lua also stores the context in this header.
	local b64 = ngx.req.get_headers()["x-dshmu-relay-proxy-ctx"]
	if type(b64) == "table" then b64 = b64[1] end
	if type(b64) == "string" and b64 ~= "" then
		local decoded = ngx.decode_base64(b64)
		if decoded then
			local ok, doc = pcall(cjson.decode, decoded)
			if ok and type(doc) == "table" then ctx = doc end
		end
	end
end
if type(ctx) ~= "table" then
	return fail(502, "relay proxy context missing")
end

-- ngx.exec() starts a fresh Lua context in the named location. Restore the
-- usage record captured in relay.lua so body_filter/log still see dimensions
-- and key_id for proxied requests.
if type(ngx.ctx.mu_usage) ~= "table" and type(ctx.usage) == "table" then
	local ok, usage = pcall(dofile, "/usr/local/lib/dsh-mu/lua/relay_usage.lua")
	if ok and usage then
		usage.begin(ctx.usage)
		ngx.ctx.mu_usage.token = tostring(ctx.usage.token or "")
	end
end

local target = tostring(ctx.target or "")
local scheme, rest = target:match("^(https?)://(.+)$")
if not scheme then
	return fail(502, "relay proxy target is invalid")
end
local hostport, path_query = rest:match("^([^/]+)(/.*)$")
if not hostport then
	hostport, path_query = rest, "/"
end
local host, port = hostport, nil
local h, p = hostport:match("^(%[.-%]):(%d+)$")
if h then
	host, port = h, tonumber(p)
else
	h, p = hostport:match("^([^:]+):(%d+)$")
	if h then host, port = h, tonumber(p) end
end
if not port then
	port = (scheme == "https") and 443 or 80
end
local path, query = path_query, ""
local qpos = path_query:find("?", 1, true)
if qpos then
	path = path_query:sub(1, qpos - 1)
	query = path_query:sub(qpos + 1)
end

local function parse_proxy(raw)
	local proxy_url = tostring(raw or ""):match("^%s*(.-)%s*$")
	local pscheme, prest = proxy_url:match("^(%a[%w+.-]*)://(.+)$")
	if not pscheme then
		return nil, "proxy URL is invalid"
	end
	if string.lower(pscheme) ~= "http" then
		return nil, "only http:// proxies are supported (HTTPS targets use CONNECT)"
	end
	local userinfo, hostpart = prest:match("^([^/@]+)@(.+)$")
	if not hostpart then
		hostpart = prest
	end
	hostpart = hostpart:match("^([^/]+)") or hostpart
	if hostpart == "" then
		return nil, "proxy URL has no host"
	end
	local auth
	if userinfo and userinfo ~= "" then
		local decoded = ngx.unescape_uri and ngx.unescape_uri(userinfo) or userinfo
		auth = "Basic " .. ngx.encode_base64(decoded)
	end
	return "http://" .. hostpart, auth
end

local proxy_url, proxy_auth = parse_proxy(ctx.proxy_url)
if not proxy_url then
	return fail(502, "proxy configuration error: " .. tostring(proxy_auth))
end

-- Request headers: copy client headers, drop hop-by-hop/auth headers, then add
-- the same ones nginx proxy_set_header adds on the normal path.
local in_headers = ngx.req.get_headers()
local headers = {}
local skip = {
	["host"] = true, ["connection"] = true, ["content-length"] = true,
	["transfer-encoding"] = true, ["proxy-connection"] = true,
	["proxy-authorization"] = true, ["accept-encoding"] = true,
	["authorization"] = true, ["x-api-key"] = true, ["api-key"] = true,
	["x-goog-api-key"] = true, ["x-dshmu-relay-proxy-ctx"] = true,
}
for k, v in pairs(in_headers) do
	local lk = string.lower(tostring(k))
	if not skip[lk] then
		if type(v) == "table" then v = v[1] end
		if v ~= nil then headers[k] = tostring(v) end
	end
end
headers["Host"] = hostport
headers["Accept-Encoding"] = ""
local auth = tostring(ctx.auth or "")
local xkey = tostring(ctx.xkey or "")
local apikey = tostring(ctx.apikey or "")
local xgoogkey = tostring(ctx.xgoogkey or "")
if auth ~= "" then headers["Authorization"] = auth end
if xkey ~= "" then headers["x-api-key"] = xkey end
if apikey ~= "" then headers["api-key"] = apikey end
if xgoogkey ~= "" then headers["x-goog-api-key"] = xgoogkey end
headers["X-Relay-Plan"] = tostring(ctx.plan or "")
headers["X-Relay-Instance"] = tostring(ctx.instance or "")

-- Request body. Large bodies are buffered by nginx into a temp file; stream the
-- file in chunks instead of reading it all into Lua memory.
ngx.req.read_body()
local body = nil
local data = ngx.req.get_body_data()
if data then
	body = data
else
	local tmp = ngx.req.get_body_file()
	if tmp then
		local fh = io.open(tmp, "rb")
		if fh then
			local size = fh:seek("end")
			fh:seek("set", 0)
			if size and size > 0 then
				headers["Content-Length"] = tostring(size)
				body = function()
					local chunk = fh:read(65536)
					if not chunk then
						fh:close()
						return nil
					end
					return chunk
				end
			else
				fh:close()
			end
		end
	end
end

local http = require "resty.http"
local httpc = http.new()
httpc:set_timeout(15000)
local proxy_opts = { http_proxy = proxy_url, https_proxy = proxy_url }
if proxy_auth then
	proxy_opts.http_proxy_authorization = proxy_auth
	proxy_opts.https_proxy_authorization = proxy_auth
end
-- no_proxy is evaluated in relay.lua before dispatching here. Do not pass it
-- again: lua-resty-http's no_proxy branch leaves an absolute path_prefix set
-- for direct HTTP requests, which origin servers may reject.
httpc:set_proxy_options(proxy_opts)
local ok, err = httpc:connect({
	scheme = scheme, host = host, port = port,
	ssl_verify = (scheme == "https"), ssl_server_name = host,
})
if not ok then
	return fail(502, "relay proxy connect failed: " .. tostring(err))
end
httpc:set_timeout(3600000)
local res, err = httpc:request({
	method = ngx.req.get_method(),
	path = path,
	query = query,
	headers = headers,
	body = body,
	version = 1.1,
})
if not res then
	return fail(502, "relay proxy upstream request failed: " .. tostring(err))
end

ngx.status = tonumber(res.status) or 502
for k, v in pairs(res.headers or {}) do
	local lk = string.lower(tostring(k))
	if lk ~= "transfer-encoding" and lk ~= "connection" and lk ~= "keep-alive"
		and lk ~= "proxy-authenticate" and lk ~= "proxy-authorization"
		and lk ~= "upgrade" then
		ngx.header[k] = v
	end
end

local reader = res.body_reader
local read_error = nil
if reader then
	while true do
		-- The chunk size makes HTTP/1.0 responses without Content-Length
		-- stream instead of being read to EOF. A "closed" error can carry
		-- the final partial chunk; forward it before stopping.
		local chunk, rerr = reader(65536)
		if chunk and #chunk > 0 then
			ngx.print(chunk)
			ngx.flush(true)
		end
		if rerr then
			if rerr ~= "closed" then read_error = rerr end
			break
		end
		if not chunk then break end
	end
end
if read_error then
	ngx.log(ngx.ERR, "dshmu relay proxy: upstream body read failed: ",
		tostring(read_error))
	httpc:close()
else
	httpc:set_keepalive(2000, 32)
end
