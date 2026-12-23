-- logout.lua - clear the platform session and return to the login page.
local mu = require "dshmu"

ngx.header["Set-Cookie"] = {
	mu.clear_cookie(mu.SESSION_COOKIE),
	mu.clear_cookie(mu.CSRF_COOKIE),
}
ngx.header["Cache-Control"] = "no-store"
local cfg = mu.config() or {}
local target = "/login"
-- A local session cannot clear the identity provider's own cookie. When an
-- external logout URL is configured, prefer it so the next request does not
-- silently sign the user back in.
if tostring(cfg.forward_auth_url or "") ~= ""
	and tostring(cfg.forward_auth_logout_url or "") ~= "" then
	target = tostring(cfg.forward_auth_logout_url)
end
return ngx.redirect(target, 302)
