# ForwardAuth 接入

> 适用版本：1.9.379+  
> 相关配置：`forward_auth_url` / `forward_auth_login_url` / `forward_auth_logout_url` /
> `forward_auth_user_header` / `forward_auth_timeout_ms`

dsh-mu 支持用外部 **ForwardAuth** 服务接管平台访问，不把 OIDC/LDAP 客户端内置进平台。
本地密码登录始终保留，作为外部认证不可用时的应急入口。

## 1. 工作方式

开启后，浏览器访问受保护页面时：

```text
浏览器 → dsh-mu gateway
          ├─ 有有效本地签名会话 → 直接通过（本地登录保底）
          └─ 否则调用 forward_auth_url
               ├─ 2xx 且返回用户名头 → 映射到已有平台账号 → 通过
               ├─ 401 → 浏览器跳转 forward_auth_login_url；API 返回 401 JSON
               ├─ 403 / 找不到账号 / 账号禁用 → 返回 403
               └─ 超时或 5xx → 回落到本地 /login
```

不自动创建平台账号。外部返回的用户名必须与 `users.json` 中已有账号一致（大小写不敏感
匹配时使用账号实际键名）；用户角色沿用平台账号已有角色，不在 ForwardAuth 层做组到角色
的自动提升。

## 2. 请求约定

网关以 **GET** 调用 `forward_auth_url`，不会转发请求 body。除 `forward_auth_url` 自身的
地址外，还会发送这些头：

| 头 | 含义 |
|---|---|
| `X-Forwarded-Method` / `X-Original-Method` | 原始请求方法 |
| `X-Forwarded-Uri` / `X-Forwarded-Host` / `X-Forwarded-Proto` | 原始请求信息 |
| `X-Original-URL` | 原始完整 URL |
| `X-Forwarded-For` | 客户端地址 |
| `Cookie` / `Authorization` / `Accept` / `User-Agent` | 原始请求中存在的值 |

认证服务返回：

- `2xx`：放行，读取 `forward_auth_user_header`（默认 `Remote-User`）；
- `401`：未登录；
- `403`：已认证但拒绝；
- `3xx` 且带 `Location`：浏览器按 `Location` 跳转；
- `5xx` / 超时：视为认证服务故障，回落到本地登录页。

认证服务返回的 `Set-Cookie` 会转交给浏览器。

## 3. 登录与退出跳转

- `forward_auth_login_url`：未登录浏览器跳转的外部登录地址。
  - 支持 `{next}` 占位符，替换为 URL 编码后的原始目标地址；
  - 不写占位符时自动追加 `next=<编码后的目标>`（若地址已有查询参数则用 `&` 拼接）；
  - 留空时未登录用户回到平台自带的 `/login`。
- `forward_auth_logout_url`：点击退出时清理本地 Cookie 后跳转的外部登出地址。
  - 留空时回到 `/login`，但外部 IdP 的会话可能仍保留，下一次请求可能被自动重新登录。
  - 建议配置为外部认证系统真正的登出地址。
- 平台自带的 `/login` 页面仍显示本地用户名/密码表单；配置了外部登录地址时，页面底部也会
  出现「使用外部登录 · SSO」按钮，便于从本地登录页切换到外部登录。

## 4. 配置

管理台：**配置 → 外部认证（ForwardAuth）**。

或命令行：

```text
dsh-muctl config forward_auth_url 'http://127.0.0.1:9091/api/authz/auth-request'
dsh-muctl config forward_auth_login_url 'https://auth.example/login?rd={next}'
dsh-muctl config forward_auth_logout_url 'https://auth.example/logout'
dsh-muctl config forward_auth_user_header 'Remote-User'
dsh-muctl config forward_auth_timeout_ms 3000
dsh-muctl sync
```

`forward_auth_url` 留空即关闭 ForwardAuth。

### 示例：Authelia

```text
forward_auth_url        = http://127.0.0.1:9091/api/authz/auth-request
forward_auth_login_url  = https://auth.example/?rd={next}
forward_auth_logout_url = https://auth.example/logout
forward_auth_user_header = Remote-User
```

Authelia 的 auth-request 端点会读取 `X-Original-URL` / `X-Original-Method`，并返回
`Remote-User` 等响应头。

### 示例：Authentik

```text
forward_auth_url        = http://127.0.0.1:9000/outpost.goauthentik.io/auth/nginx
forward_auth_user_header = X-authentik-username
```

Authentik 的输出用户名头是 `X-authentik-username`（按实际部署的 outpost 配置填写）。

> 不同 ForwardAuth 服务的登录地址参数名不同（如 `rd`、`redirect`、`next`），
> 用 `{next}` 占位符显式写出最稳妥。

## 5. 安全边界

- 平台**不信任**客户端直接发送的用户名响应头；只读取配置的 ForwardAuth 地址返回的响应。
- 外部认证请求只发往配置的地址，不跟随认证服务的跳转；`3xx` 的 `Location` 只用于浏览器跳转。
- 外部返回 403、账号不存在或账号被禁用时返回 403，不自动建号。
- 本地登录仍然可用；转发请求时 `Authorization` / `Cookie` 会带给认证服务，认证服务的
  会话 Cookie 需按实际部署放在正确的域/路径上。
- 平台自带的会话 Cookie 签名和用户级 epoch 逻辑不变；ForwardAuth 身份不写入本地会话 Cookie。

## 6. 暂不包含

- 内置 OIDC RP / LDAP 客户端；
- ForwardAuth 组到平台角色的自动映射；
- 在线会话列表、单条撤销与会话管理页；
- 多 ForwardAuth provider 路由（当前一套平台配置）。
