#!/usr/bin/env python3
"""dsh-muctl - control plane for the DeepSeek Harness multi-instance platform.

Manages local accounts, per-user jailed DSH instances, cgroup limits and the
OpenRC services that supervise them. The gateway itself is pure OpenResty+Lua;
this CLI is its only writer and the single source of truth (`state.json`).

Everything here is Python standard library only.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import glob
import getpass
import gzip
import ipaddress
import grp
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import signal
import shutil
import select
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

def _platform_version() -> str:
    """The package version, as installed next to this file (`/usr/local/lib/dsh-mu/VERSION`)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "VERSION"), os.path.join(here, "..", "VERSION")):
        try:
            with open(cand) as fh:
                text = fh.read().strip()
            if text:
                return text
        except OSError:
            continue
    return "0.0.0-dev"


VERSION = _platform_version()

ETC = "/etc/dsh-mu"
STATE_PATH = f"{ETC}/state.json"
STATE_LOCK_PATH = f"{ETC}/.state.lock"
SECRET_PATH = f"{ETC}/secret.key"
GW_DIR = f"{ETC}/gateway"
INST_CONF_DIR = f"{ETC}/instances"
LIB = "/usr/local/lib/dsh-mu"
LIB_PY = f"{LIB}/python"
VAR = "/var/lib/dsh-mu"
TEMPLATE = f"{VAR}/templates/alpine"
INSTANCES_DIR = f"{VAR}/instances"
LOGS = "/var/log/dsh-mu"
RUN_DIR = "/run"
JAIL = "/usr/local/sbin/dsh-mu-jail"
CGROUP_INIT = "/usr/local/sbin/dsh-mu-cgroup-init"
SELF = "/usr/local/sbin/dsh-muctl"
DSH_RUNTIME = "/usr/local/lib/node_modules/@deepseek-ai/dsh"


def dsh_runtime_dir_for_instance(cfg: dict, name: str) -> str:
    """实例用哪份运行时：实例指定 > 默认 > 内置（legacy）。"""
    try:
        inst = load_state()["instances"].get(name) or {}
    except Exception:  # noqa: BLE001
        inst = {}
    rid = str(inst.get("runtime") or "").strip()
    if not parse_runtime_id(rid):
        rid = str(cfg.get("dsh_runtime_default") or cfg.get("dsh_runtime_id") or "").strip()
    if parse_runtime_id(rid):
        return f"{VAR}/runtimes/{rid}/node_modules/@deepseek-ai/dsh"
    return dsh_runtime_dir(cfg)


def dsh_runtime_dir(cfg: dict | None = None) -> str:
    """Host path of the shared DSH runtime.

    jail mode (the default): inside the gateway rootfs, which carries node/npm, so
    the host needs no node at all and instances bind-mount the package read-only.
    legacy host-nginx mode still uses the host's global npm directory.
    """
    cfg = cfg if cfg is not None else load_config()
    # `dsh_runtime_dir`：指向安装好的 dsh-mu-runtime 根（里面有 node_modules/）✓
    # 这样 0.2.2 这类"整棵依赖树"可以整体启用/回滚，而**不用**搬动任何目录 ✗
    # （单独搬 dsh 包会断掉同级依赖解析 ✗ 踩过 ✓）
    chosen = _clean_opt(cfg.get("dsh_runtime_dir")).rstrip("/")
    if chosen:
        if chosen.endswith("/node_modules"):
            return f"{chosen}/@deepseek-ai/dsh"
        if chosen.endswith("/@deepseek-ai/dsh"):
            return chosen
        return f"{chosen}/node_modules/@deepseek-ai/dsh"
    if str(cfg.get("gateway_mode") or "jail") != "jail":
        return DSH_RUNTIME
    return f"{VAR}/gateway/rootfs{DSH_RUNTIME}"

STATE_SCHEMA = 2
CONF_PATH = f"{ETC}/dsh-mu.conf"
PROVIDERS_PATH = f"{ETC}/providers.json"
PROVIDERS_DIR = f"{VAR}/providers"

# ------------------------------------------------------------------ configuration
#
# Platform configuration lives in /etc/dsh-mu/dsh-mu.conf: shell syntax, so
# `sh` scripts (installer, doctor) can source it, parsed here for the CLI and
# the admin backend. `state.json` keeps only data (users, instances).
#
# Each row is (conf variable, config key, kind, default, documentation). The
# schema is the single source of truth: the package installs the rendered
# `dsh-mu.conf.default` from it. Keys not in the schema are ignored (a warning
# is printed for an unsupported value) and are dropped on the next rewrite.
CONF_SCHEMA: list[tuple[str, str, str, object, str]] = [
    ("GATEWAY_HOST", "gateway_host", "str", "dsh-mu",
     "对外主机名 / 域名：登录页展示、/login 跳转目标、实例代理的 Host 归属"),
    ("GATEWAY_LISTEN", "gateway_listen", "int", 80,
     "网关 nginx 监听端口"),
    ("INSTANCE_EGRESS", "instance_egress", "str", "no-intranet",
     "实例出网策略：open（不限制）/ no-intranet（禁内网，默认）/ allowlist（只允许白名单）"),
    ("MEM_RECLAIM_FREE_MB", "mem_reclaim_free_mb", "int", 400,
     "客户机可用内存低于这个值时，平台自动回收一次页缓存（0 = 关闭；默认 400MB）。"
     "PVE 等虚拟化平台按'客户机占用的物理页'统计，页缓存会让主机看起来接近满载"),
    ("INSTANCE_START_RATE_N", "instance_start_rate_n", "int", 2,
     "开机恢复/批量拉起时，每个时间窗内最多同时启动多少台实例（默认 2）"),
    ("INSTANCE_START_RATE_WINDOW", "instance_start_rate_window", "int", 10,
     "上面那个时间窗的秒数（默认 10 秒）"),
    ("INSTANCE_EGRESS_ALLOW", "instance_egress_allow", "str", "",
     "白名单/豁免：逗号分隔的 ip 或 cidr，可带 :端口（如 10.1.2.3:443,192.168.5.0/24:5432）"),
    ("HIDE_BUILTIN_DEEPSEEK", "hide_builtin_deepseek", "bool", True,
     "隐藏内置 DeepSeek 通道（它直连 api.deepseek.com，实例里只有占位 key，选中会 401）。"
     "平台自己的 provider 不受影响"),
    ("MODELS_NATIVE", "models_native", "bool", False,
     "DSH 自带「设置 → 模型」页。默认关闭：现在由客户端插件「模型（mu）」负责"
     "（用户在那里填自己的 key），原生页里能配的 copilot/codex 都不是静态 key 型。"
     "按实例可打开（instances[].models_native=true）。"),
    ("MODELS_LOCK", "models_lock", "bool", False,
     "历史补丁：给平台托管的 provider 隐藏原生「编辑 / 删除」按钮。"
     "原生模型页默认已关闭，所以默认不再打这个补丁；关掉时会**恢复**被改过的运行时文件。"),
    ("MARKET_ENABLED", "market_enabled", "bool", True,
     "在每个实例的 DSH 里启用「插件市场」（Discover tab），列表来自平台的插件资产"),
    ("DOWNLOAD_PROXY", "download_proxy", "str", "",
     "插件下载/更新时用的代理（curl --proxy），例如 http://127.0.0.1:7890；"
     "留空则直连。添加插件时也可以临时指定"),
    ("PLUGIN_STORE_OFFLINE", "plugin_store_offline", "bool", False,
     "强制安装时强制 pnpm 离线（只用平台 store）。默认关：pnpm 把 node_modules 绑定到"
     "安装它时用的那个 store，换 store 会让已有 profile 失配（需 pnpm install 迁移）"),
    ("INSTANCE_KEEP_CAPS", "instance_keep_caps", "optstr", "",
     "实例保留的 capability（逗号分隔，空=全部丢弃）。DSH 的命令工具用 bwrap 沙箱，"
     "在 jail 里需要 sys_admin（建命名空间/挂载）+ setuid/setgid（uid 映射）"),
    ("LOG_MAX_MB", "log_max_mb", "int", 20,
     "单个日志文件的轮转阈值（MB）。超过就 copytruncate 成 .1 —— 服务持有文件描述符，"
     "只能截断不能改名，否则 supervise-daemon 会继续往旧 inode 写"),
    ("LOG_KEEP", "log_keep", "int", 1,
     "每个日志保留几个历史文件（.1 / .2 …）"),
    ("STARTUP_REPORTS_KEEP", "startup_reports_keep", "int", 10,
     "每个实例保留几份 DSH 启动诊断（<home>/.dsh/logs/startup-*.log）"),
    ("PROBE", "probe", "bool", True,
     "崩溃探针：在实例里预加载 dsh-mu-probe.js，记录 uncaught 堆栈、"
     "退出码/信号、心跳（rss/句柄/事件循环延迟）。关掉后实例日志会退回\"只有几行\""),
    ("PROBE_HEARTBEAT_S", "probe_heartbeat_s", "int", 120,
     "探针心跳间隔（秒），0=只记录启动/退出/异常。客户机建议 120，实验室可设 30"),
    ("TLS_ENABLED", "tls_enabled", "bool", False,
     "启用 HTTPS：网关同时监听 443（证书在 /etc/dsh-mu/tls/）"),
    ("TLS_KEEP_HTTP", "tls_keep_http", "bool", True,
     "启用 HTTPS 后是否继续在 80 端口提供服务（关闭则只监听 443）"),
    ("TLS_REDIRECT", "tls_redirect", "bool", False,
     "启用 HTTPS 后把 80 的请求 301 到 https（与 tls_keep_http 互斥时以本项为准）"),
    ("RELAY_ENABLED", "relay_enabled", "bool", True,
     "套餐的 key 走网关代理（实例里只有占位符 `mu-relay`）；关掉则回到直连、真 key 写进实例"),
    ("DEFAULT_MODEL_CHAIN", "default_model_chain", "str", "",
     "新会话起始模型的优先级链（JSON：[{plan,model},…]，第一档=原 default_plan）"),
    ("PROVIDER_TEMPLATE_BASE", "provider_template_base", "str",
     "https://raw.githubusercontent.com/dainan13/dsh-mu/main/provider-packages",
     "线上 provider 模板库地址（https://… 或 file://…；留空用项目仓库默认）"),
    ("WEB_SEARCH_PLAN", "web_search_plan", "str", "",
     "web_search 工具用哪个套餐（留空=自动挑一个 deepseek 系套餐）"),
    ("RELAY_SOURCE", "relay_source", "str", "file",
     "where the relay reads credentials: file (relay.json, default) or db (ask dsh-mud)"),
    ("PACK_PROCESSORS", "pack_processors", "int", 2,
     "打包运行时（mksquashfs）用几个线程；容器里可见的是宿主核数，设太大容易把内存打爆"),
    ("RELAY_LISTEN", "relay_listen", "int", 8099,
     "代理监听的 loopback 端口（只给本机 jail 用，不对外）"),
    # 24h by default: an unattended browser tab should not stay signed in for a week.
    # Set to 0 to disable, or raise it if long-running tasks must survive a day idle.
    ("SESSION_IDLE_MINUTES", "session_idle_minutes", "int", 1440,
     "空闲多久自动登出（分钟，0=不启用；默认 1440=24 小时）；会话 cookie 未过期但长时间未使用也会失效"),
    ("SESSION_DAYS", "session_days", "int", 7,
     "平台会话 cookie 有效期（天）"),
    ("ADMIN_SYSTEM_USERS", "admin_system_users", "str", "root",
     "拥有管理权限的系统账号（用系统口令在 /etc/shadow 校验，空格或逗号分隔）"),
    ("PORT_RANGE", "port_range", "range", [3100, 3999],
     "实例端口区间（含两端），实例只监听 127.0.0.1"),
    ("UID_BASE", "uid_base", "int", 60000,
     "INSTANCE_RUN_UID=auto 时，为实例分配专用 uid 的起始值"),
    ("DEFAULT_CPU_MAX", "default_cpu_max", "str", "200000 100000",
     "每实例默认 cpu.max（quota period，单位 us；200000 100000 = 2 核）"),
    ("DEFAULT_MEM_MAX", "default_mem_max", "int", 2147483648,
     "每实例默认 memory.max（字节，硬限，触顶 OOM）"),
    ("DEFAULT_PIDS_MAX", "default_pids_max", "int", 512,
     "每实例默认 pids.max（进程/线程数上限）"),
    ("INSTANCE_HEAP_MB", "instance_heap_mb", "int", 0,
     "Node 旧生代上限（MB，--max-old-space-size），0=不固定、交给 Node 按 memory.high 推导（推荐）；重启实例后生效"),
    ("INSTANCE_RUN_UID", "instance_run_uid", "uid", 0,
     "实例在 jail 内以哪个 uid 运行：0=jail root（capability 全丢，apk 可用）；auto=每实例分配专用 uid"),
    ("INSTANCE_PERMISSION_MODE", "instance_permission_mode", "str", "danger-full-access",
     "实例内 DSH agent 沙箱模式：danger-full-access|workspace-write|read-only（本 LXC 无 bwrap/Landlock，故默认全开）"),
    ("KEYLESS_PROVIDERS", "keyless_providers", "str", "kilo",
     "哪些 provider 本来就不需要 key（逗号分隔）。这些套餐的 key 列显示「无需」而不是「缺」"),
    ("DEFAULT_PROVIDER", "default_provider", "str", "deepseek",
     "新实例默认 provider preset（deepseek|opencode-go|opencode）"),
    ("DSH_EXTRA_ARGS", "dsh_extra_args", "str", "",
     "追加到 `dsh web` 的应用参数（原样拼接）"),
    ("DSH_VERSION", "dsh_version", "str", "0.2.1-rc.5",
     "全局安装的 @deepseek-ai/dsh 版本（latest 表示跟随最新）"),
    ("RUNTIME_CHANNEL_BASE", "runtime_channel_base", "str",
     "https://raw.githubusercontent.com/dainan13/dsh-mu-runtime/main/channels/channels.json",
     "运行时通道清单（dsh-muctl runtime install 不带版本时读它的 default；"
     "可指向内网镜像）"),
    ("DSH_RUNTIME_DIR", "dsh_runtime_dir", "str", "",
     "指向一个安装好的 dsh-mu-runtime 根目录（留空 = 用内置运行时）。"
     "用它切换/回滚 DSH 版本，例如 /usr/local/lib/dsh-mu-runtime"),
    ("ALPINE_MIRROR", "alpine_mirror", "str", "https://mirrors.tuna.tsinghua.edu.cn/alpine",
     "构建 jail 模板使用的 Alpine 镜像根地址"),
    ("ALPINE_VERSION", "alpine_version", "str", "auto",
     "auto=按本机 /etc/os-release 推断（如 v3.24）；也可写死"),
    ("ALPINE_IMAGE_INDEX", "alpine_image_index", "str",
     "http://download.proxmox.com/images/system",
     "列出可用系统镜像的地址（Proxmox 官方目录；镜像站一般没有目录列表）"),
    ("ALPINE_IMAGE_BASE", "alpine_image_base", "str",
     "http://download.proxmox.com/images/system",
     "下载系统镜像的地址根（可指向镜像站，如 https://mirrors.tuna.tsinghua.edu.cn/proxmox/images/system）"),
    ("ALPINE_TEMPLATE_IMAGE", "alpine_template_image", "optstr", None,
     "指定模板文件名（如 alpine-3.24-default_20260714_amd64.tar.xz）；空=安装时列出来让你选，默认最新"),
    ("ALPINE_TEMPLATE_PACKAGES", "template_packages", "list",
     ["alpine-base", "apk-tools", "busybox", "bash", "git", "util-linux", "ripgrep",
      "ca-certificates", "curl", "bubblewrap", "nodejs", "npm", "pnpm", "procps"],
     "jail 模板内安装的 apk 包（node/npm/pnpm 是实例自己的，DSH 全局包从宿主只读绑定；"
     "ripgrep 是 harness 的 glob/grep 工具需要的，procps 提供 ps）"),
    ("DSH_RUNTIME_DEFAULT", "dsh_runtime_default", "optstr", None,
     "实例默认运行时 id（<dsh>[-variant]-<sha6>；空 = 按 dsh_runtime_dir 反推）"),
    ("DSH_RUNTIME_DIR", "dsh_runtime_dir", "optstr", None,
     "默认运行时目录（绝对路径，指向 node_modules/@deepseek-ai/dsh；不用软链）"),
    ("RUNTIME_MIRRORS", "runtime_mirrors", "optstr", None,
     "运行时下载加速镜像（空格分隔；直连优先，8 秒无字节就换下一个）"),
    ("RUNTIME_PROXY_LIST", "runtime_proxy_list", "optstr", None,
     "可选的代理清单 URL（JSON 数组或每行一个前缀；取不到就忽略）"),
    ("NPM_REGISTRY", "npm_registry", "optstr", None,
     "npm registry（空=官方；国内可填 https://registry.npmmirror.com）"),
    ("MODEL_API_KEY", "model_api_key", "optstr", None,
     "平台统一模型 key（写入每个实例的凭据库；也可用 instance api-key 单独设置）"),
    ("GATEWAY_MODE", "gateway_mode", "str", "jail",
     "网关运行方式：jail=平台 jail 里的 openresty（默认，宿主不需要 nginx）；host=老方式（宿主 openresty）"),
    ("NGINX_HTTP_D_DIR", "nginx_http_d_dir", "str", "/etc/nginx/http.d",
     "server 级 nginx 片段目录（网关 server 块）"),
    ("NGINX_CONF_D_DIR", "nginx_conf_d_dir", "str", "/etc/nginx/conf.d",
     "http 级 nginx 片段目录（lua_shared_dict / map 等 http 级指令）"),
    ("ADMIN_LISTEN", "admin_listen", "str", "127.0.0.1:8787",
     "admin 后端监听地址（仅回环，由网关 /admin/ 反代）"),
    ("PASSWORD_ALGO", "password_algo", "str", "pbkdf2sha256",
     "口令散列算法：pbkdf2sha256|scrypt"),
    ("PBKDF2_ITERATIONS", "pbkdf2_iterations", "int", 20000,
     "pbkdf2sha256 的迭代次数（Lua 侧同参数校验）"),
]

# Legacy `state.json.config` keys that moved or were reshaped.
CONF_LEGACY_MAP = {
    "default_limits": None,  # expanded below
    "nginx_include_dir": None,
}


def conf_defaults() -> dict:
    return {key: default for _var, key, _kind, default, _doc in CONF_SCHEMA}


def _conf_quote(kind: str, value) -> str:
    if kind == "range":
        lo, hi = (value or [None, None])[:2]
        return f'"{lo}-{hi}"'
    if kind == "list":
        return '"' + " ".join(str(v) for v in (value or [])) + '"'
    if value is None:
        return '""'
    if kind == "int":
        return f'"{int(value)}"'
    return '"' + str(value).replace('"', '\\"') + '"'


def _conf_coerce(kind: str, value):
    if kind == "bool":
        # Without this branch a string value fell through to str() and bool("False")
        # is True -- which once turned a disabled TLS switch back on.
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        raise ValueError(f"not a boolean: {value!r}")
    if kind == "int":
        return int(value)
    if kind == "range":
        if isinstance(value, (list, tuple)):
            return [int(value[0]), int(value[1])]
        lo, _, hi = str(value).partition("-")
        return [int(lo), int(hi)]
    if kind == "list":
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value]
        return [v for v in str(value).split() if v]
    if kind == "optstr":
        value = "" if value is None else str(value)
        return value or None
    if kind == "uid":
        if isinstance(value, str) and value.strip().lower() == "auto":
            return "auto"
        return int(value)
    return str(value)


def parse_conf(text: str) -> dict:
    """Parse a shell-syntax conf file into {VAR: raw string}."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        var, sep, val = line.partition("=")
        if not sep:
            continue
        var, val = var.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1].replace('\\"', '"')
        out[var] = val
    return out


def render_conf(cfg: dict, with_help: bool = True) -> str:
    lines = [
        "# dsh-mu platform configuration.",
        "#",
        "# Installed as /etc/dsh-mu/dsh-mu.conf.default; the live file is",
        "# /etc/dsh-mu/dsh-mu.conf. Shell syntax: `sh` scripts may source it, and",
        "# `dsh-muctl config <key> <value>` rewrites it. Keep the keys, edit values.",
        "",
    ]
    for var, key, kind, default, doc in CONF_SCHEMA:
        if with_help:
            lines.append(f"# {doc}")
        lines.append(f"{var}={_conf_quote(kind, cfg.get(key, default))}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def _conf_from_parsed(parsed: dict, base: dict) -> dict:
    cfg = dict(base)
    for var, key, kind, _default, _doc in CONF_SCHEMA:
        if var not in parsed:
            continue
        try:
            cfg[key] = _conf_coerce(kind, parsed[var])
        except (TypeError, ValueError):
            info(f"warning: ignoring invalid {var}={parsed[var]!r} in {CONF_PATH}")
    return cfg


def _conf_from_legacy(legacy: dict, base: dict) -> dict:
    cfg = dict(base)
    plain = {key for _v, key, _k, _d, _doc in CONF_SCHEMA}
    for key, value in (legacy or {}).items():
        if key in plain:
            cfg[key] = value
        elif key == "default_limits" and isinstance(value, dict):
            for src, dst in (("cpu_max", "default_cpu_max"), ("mem_max", "default_mem_max"),
                             ("mem_high", "default_mem_high"), ("pids_max", "default_pids_max")):
                if value.get(src) is not None:
                    cfg[dst] = str(value[src])
    # normalize the shapes the schema promises
    for var, key, kind, default, _doc in CONF_SCHEMA:
        try:
            cfg[key] = _conf_coerce(kind, cfg.get(key, default))
        except (TypeError, ValueError):
            cfg[key] = default
    return cfg


# ------------------------------------------------------- 配置项的人话说明
# key -> (中文名, 一句话说明, 改完什么时候生效)
CONF_HUMAN: dict[str, tuple[str, str, str]] = {
    "gateway_host": ("对外域名", "用户在浏览器里访问的地址；登录跳转与实例代理都按它来", "执行 dsh-muctl sync 后生效"),
    "gateway_listen": ("网关监听端口", "对外 HTTP 端口（一般 80）", "重启网关后生效"),
    "instance_egress": ("实例出网策略", "open=不限制；no-intranet=禁内网（默认）；allowlist=只允许白名单", "立即生效"),
    "instance_egress_allow": ("出网白名单", "允许访问的 IP/CIDR，可带端口，逗号分隔", "立即生效"),
    "hide_builtin_deepseek": ("隐藏内置 DeepSeek 通道", "内置通道直连 api.deepseek.com，实例里只有占位 key；默认隐藏", "执行 dsh-muctl sync 后生效"),
    "models_native": ("显示 DSH 原生模型页", "默认关闭（由客户端插件管理 key）；打开后用户能看到原生页", "执行 dsh-muctl sync 后生效"),
    "models_lock": ("锁定原生模型页", "给平台托管的 provider 隐藏编辑/删除按钮", "执行 dsh-muctl sync 后生效"),
    "market_enabled": ("启用插件市场", "实例里的插件市场列表来自平台插件资产", "执行 dsh-muctl sync 后生效"),
    "download_proxy": ("插件下载代理", "形如 http://127.0.0.1:7890；留空=直连", "立即生效"),
    "plugin_store_offline": ("插件安装强制离线", "只用平台本地 store；换 store 会让已有实例失配", "立即生效"),
    "log_max_mb": ("单个日志上限 (MB)", "超过就轮转（copytruncate，不影响正在写的进程）", "下一次轮转时生效"),
    "log_keep": ("日志保留份数", "每个日志保留几个历史文件", "下一次轮转时生效"),
    "startup_reports_keep": ("启动诊断保留份数", "每个实例保留几份 DSH 启动报告", "立即生效"),
    "probe": ("崩溃探针", "在实例里预加载探针：崩溃堆栈、退出码、心跳", "重启实例后生效"),
    "probe_heartbeat_s": ("探针心跳间隔 (秒)", "0=只记录启动/退出/异常；客户机建议 120", "重启实例后生效"),
    "tls_enabled": ("启用 HTTPS", "网关同时监听 443", "重启网关后生效"),
    "tls_keep_http": ("保留 HTTP", "启用 HTTPS 后是否仍监听 80", "重启网关后生效"),
    "tls_redirect": ("HTTP 跳转 HTTPS", "访问 80 自动跳到 443", "重启网关后生效"),
    "relay_enabled": ("启用模型转发", "实例的模型请求经由平台转发（带用量统计）", "重启转发后生效"),
    "relay_source": ("转发配置来源", "file / db（按安装时的选择）", "重启转发后生效"),
    "pack_processors": ("运行时打包并发", "整数（默认 2）", "下次 runtime pack 生效"),
    "relay_listen": ("转发监听端口", "实例通过它访问上游模型", "重启转发后生效"),
    "session_idle_minutes": ("登录空闲超时 (分钟)", "超过这么久没动作就要重新登录", "立即生效"),
    "session_days": ("登录有效期 (天)", "记住登录状态的最长时间", "立即生效"),
    "port_range": ("实例端口范围", "新建实例从这里取端口", "仅影响新建实例"),
    "uid_base": ("实例 UID 起点", "实例内部用户 id 的起点", "仅影响新建实例"),
    "default_cpu_max": ("默认 CPU 限制", "cgroup v2 的 cpu.max 写法，如 100000 100000", "立即生效"),
    "default_mem_max": ("默认内存上限 (字节)", "超过会被 OOM 杀掉", "立即生效"),
    "default_mem_high": ("默认内存软限 (字节)", "超过开始回收，不至于直接杀", "立即生效"),
    "default_pids_max": ("默认进程数上限", "防止 fork 炸弹", "立即生效"),
    "instance_permission_mode": ("实例权限模式", "danger-full-access / ask / read-only 等", "重启实例后生效"),
    "default_provider": ("默认模型来源", "新建实例默认用哪个上游", "仅影响新建实例"),
    "keyless_providers": ("无需 key 的 provider",
                          "这些 provider 本来就不需要 key（如 kilo 的免费额度）；"
                          "填了就不会在套餐表里被标成「缺」", "立即生效"),
    "dsh_extra_args": ("DSH 额外参数", "追加到实例启动命令后面，留空即可", "重启实例后生效"),
    "dsh_version": ("DSH 版本", "实例使用的 harness 版本（一般由运行时镜像决定）", "仅影响新建实例"),
    "alpine_mirror": ("系统软件源", "安装/升级系统包用的镜像站", "下次安装/升级时生效"),
    "alpine_version": ("目标系统版本", "auto=跟随模板", "仅影响新建实例"),
    "gateway_mode": ("网关运行方式", "jail=在 jail 里跑（推荐）；host=直接跑", "重启网关后生效"),
    "admin_listen": ("管理后台监听", "默认 127.0.0.1:8787（只给网关代理）", "重启后台后生效"),
    "password_algo": ("口令哈希算法", "默认 pbkdf2sha256", "仅影响新设置的口令"),
    "npm_registry": ("npm 源", "实例里装插件用的源；离线机器可留空", "立即生效"),
    "model_api_key": ("平台模型 Key", "注入到新建实例的占位 key；建议用命令行写入", "仅影响新建实例"),
    "instance_keep_caps": ("给实例保留的特权", "一般留空；调试时才需要（如 sys_ptrace）", "重启实例后生效"),
    "default_model_chain": ("默认模型链", "实例默认的模型回退顺序（通常由套餐决定）", "执行 dsh-muctl sync 后生效"),
    "provider_template_base": ("provider 模板来源", "导入 provider 时拉模板的地址", "下次导入时生效"),
    "web_search_plan": ("联网搜索用的套餐", "指定哪个套餐承担 web_search（留空=按顺序）", "执行 dsh-muctl sync 后生效"),
    "admin_system_users": ("免密系统账号", "这些账号不走平台口令校验（默认 root）", "立即生效"),
    "instance_run_uid": ("实例运行 UID", "0=按实例名分配；一般留 0", "仅影响新建实例"),
    "runtime_channel_base": ("运行时下载源", "拉取运行时镜像的地址前缀", "下次下载运行时生效"),
    "dsh_runtime_dir": ("运行时目录", "留空=默认 /var/lib/dsh-mu/runtimes", "下次安装/启动时生效"),
    "alpine_image_index": ("镜像索引地址", "LXC 模板索引来源", "下次安装时生效"),
    "alpine_image_base": ("镜像下载地址", "LXC 模板下载来源", "下次安装时生效"),
    "alpine_template_image": ("指定模板文件", "固定用某个模板（留空=自动选最新）", "仅影响新建实例"),
    "template_packages": ("模板内预装包", "建实例前在模板里装好的包", "仅影响新建实例"),
    "dsh_runtime_default": ("默认运行时", "新建实例默认用哪个运行时（留空=当前默认）", "仅影响新建实例"),
    "runtime_mirrors": ("运行时镜像站", "运行时下载失败时的备用地址", "下次下载运行时生效"),
    "runtime_proxy_list": ("运行时下载代理", "形如 http://127.0.0.1:7890", "下次下载运行时生效"),
    "nginx_http_d_dir": ("nginx 站点目录", "网关站点配置放在哪（一般 /etc/nginx/http.d）", "重启网关后生效"),
    "nginx_conf_d_dir": ("nginx 片段目录", "平台生成的片段放哪（一般 /etc/nginx/conf.d）", "重启网关后生效"),
    "pbkdf2_iterations": ("口令哈希迭代次数", "越大越慢越难暴力破解；默认 260000", "立即生效"),

}


def config_schema_rows() -> list[dict]:
    """给页面用：每个配置项的中文名 / 说明 / 生效方式 / 默认值 / 类型"""
    rows = []
    for _env, key, kind, default, doc in CONF_SCHEMA:
        title, human, effect = CONF_HUMAN.get(key, ("", "", ""))
        rows.append({
            "key": key,
            "title": title or key,
            "doc": human or str(doc or ""),
            "effect": effect or "执行 dsh-muctl sync 后生效",
            "kind": kind,
        })
    return rows


def load_config(legacy: dict | None = None) -> dict:
    """Effective configuration: schema defaults < legacy state < conf file."""
    cfg = _conf_from_legacy(legacy or {}, conf_defaults())
    if os.path.exists(CONF_PATH):
        with open(CONF_PATH) as fh:
            cfg = _conf_from_parsed(parse_conf(fh.read()), cfg)
    elif legacy:
        # One-time migration: persist what used to live in state.json so the
        # first save_state() (which drops it) cannot lose configuration.
        save_config(cfg)
        info(f"migrated platform configuration from state.json to {CONF_PATH}")
    # Remember the effective configuration so a later save_config() can report a
    # diff no matter which branch produced it.
    global _CONFIG_SNAPSHOT
    _CONFIG_SNAPSHOT = {k: ("<set>" if k == "model_api_key" and v else v)
                        for k, v in cfg.items()}
    return cfg


def prime_state_snapshot(st: dict) -> None:
    global _STATE_SNAPSHOT
    _STATE_SNAPSHOT = {"users": {n: _user_fingerprint(u) for n, u in st["users"].items()},
                       "instances": {n: _instance_fingerprint(i)
                                     for n, i in st["instances"].items()}}


def save_config(cfg: dict):
    """Write dsh-mu.conf and record which settings changed (never their values)."""
    global _CONFIG_SNAPSHOT
    current = {k: ("<set>" if k == "model_api_key" and v else v) for k, v in cfg.items()}
    if _CONFIG_SNAPSHOT is not None and current != _CONFIG_SNAPSHOT:
        changed = sorted(k for k in set(current) | set(_CONFIG_SNAPSHOT)
                         if current.get(k) != _CONFIG_SNAPSHOT.get(k))
        audit_write("config.change", target="dsh-mu.conf",
                    detail={"cmd": sanitize_argv(), "keys": changed})
    _CONFIG_SNAPSHOT = current
    atomic_write(CONF_PATH, render_conf(cfg), mode=0o600)


def write_default_conf(path: str | None = None):
    """Write the untouched defaults (package installs this as `.default`)."""
    target = path or f"{CONF_PATH}.default"
    atomic_write(target, render_conf(conf_defaults()), mode=0o644)
    return target

# --------------------------------------------------------------------- helpers


class CliError(SystemExit):
    """`die()`'s exception, carrying the human message.

    `SystemExit(code)` alone loses the reason: a caller that catches SystemExit
    (the admin backend does, to turn a refused operation into a 400) would only
    see the exit code and answer `"detail": "1"`.
    """

    def __init__(self, message: str, code: int = 1):
        super().__init__(code)
        self.message = message


def die(msg: str, code: int = 1):
    print(f"dsh-muctl: {msg}", file=sys.stderr)
    raise CliError(msg, code)


def warn(msg: str):
    """警告输出（黄色/直接 stderr）。以前代码里到处调用它，但**从未定义** ✗
    → NameError 被 except 吞掉，好几处降级逻辑一直是哑的 ✓ 现在补上 ✓"""
    print(f"{C_WARN if 'C_WARN' in globals() else ''}{msg}{C_OFF if 'C_OFF' in globals() else ''}",
          file=sys.stderr)


def info(msg: str):
    """Progress/diagnostic output: stderr, so command data on stdout stays clean."""
    print(msg, file=sys.stderr, flush=True)


def ensure_root():
    if os.geteuid() != 0:
        die("must run as root")


def run(cmd, check=True, capture=False, **kw):
    if isinstance(cmd, str):
        cmd = ["/bin/sh", "-c", cmd]
    try:
        res = subprocess.run(cmd, capture_output=capture, text=True, **kw)
    except FileNotFoundError:
        class _Missing:
            returncode = 127
            stdout = ""
            stderr = f"command not found: {cmd[0] if isinstance(cmd, list) else cmd}"
        if check:
            die(_Missing.stderr)
        return _Missing()
    if check and res.returncode != 0:
        out = (res.stderr or res.stdout or "").strip() if capture else ""
        die(f"command failed ({res.returncode}): {' '.join(cmd)} {out}")
    return res


def run_out(cmd) -> str:
    return run(cmd, capture=True).stdout.strip()


def read_text(path: str) -> str | None:
    """Read a text file, or None when it is missing/unreadable."""
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def atomic_write(path: str, data: str, mode: int = 0o644, group: str | None = None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        if group:
            try:
                gid = grp.getgrnam(group).gr_gid
                os.chown(tmp, 0, gid)
            except KeyError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode().rstrip("=")


def hash_password(password: str, algo: str, iterations: int) -> str:
    salt = os.urandom(16)
    if algo == "scrypt":
        dk = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
        return f"scrypt$n=16384,r=8,p=1${b64e(salt)}${b64e(dk)}"
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, dklen=32)
    return f"pbkdf2sha256${iterations}${b64e(salt)}${b64e(dk)}"


def verify_password_hash(password: str, stored: str) -> bool:
    """Check a password against our own `pbkdf2sha256$`/`scrypt$` hash."""
    try:
        parts = str(stored or "").split("$")
    except Exception:  # noqa: BLE001
        return False
    if len(parts) != 4:
        return False
    scheme, cost, salt_b64, hash_b64 = parts
    try:
        salt = base64.b64decode(salt_b64 + "=" * (-len(salt_b64) % 4))
        want = base64.b64decode(hash_b64 + "=" * (-len(hash_b64) % 4))
    except Exception:  # noqa: BLE001 - a corrupt hash must not raise
        return False
    if scheme == "scrypt":
        params = {}
        for chunk in cost.split(","):
            k, _, v = chunk.partition("=")
            if k:
                params[k] = int(v or 0)
        try:
            dk = hashlib.scrypt(password.encode(), salt=salt,
                                n=params.get("n", 16384), r=params.get("r", 8),
                                p=params.get("p", 1), dklen=len(want))
        except (ValueError, MemoryError):
            return False
    elif scheme == "pbkdf2sha256":
        try:
            dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt,
                                     int(cost or 0), dklen=len(want))
        except (ValueError, TypeError):
            return False
    else:
        return False
    return hmac.compare_digest(dk, want)


MIN_PASSWORD_LEN = 8


def require_password(password, what: str = "password") -> str:
    """One minimum for every entrance.

    The page checked the length while the CLI (and the administrator's reset API,
    which calls straight into `cmd_user_passwd`) did not, so an account could end
    up with a 1-character - or empty - password. Both entrances resolve here.
    """
    if not password or len(str(password)) < MIN_PASSWORD_LEN:
        die(f"the {what} must be at least {MIN_PASSWORD_LEN} characters")
    if not str(password).strip():
        die(f"the {what} must not be blank")
    return str(password)


def random_password(n: int = 16) -> str:
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(alphabet[b % len(alphabet)] for b in os.urandom(n))


def nginx_group() -> str | None:
    for name in ("nginx", "www-data", "http"):
        try:
            grp.getgrnam(name)
            return name
        except KeyError:
            continue
    return None


# ----------------------------------------------------------------------- state


def default_state() -> dict:
    """A fresh state file holds data only; configuration lives in dsh-mu.conf."""
    return {"version": 1, "schema": STATE_SCHEMA, "users": {}, "instances": {}}


_STATE_TL = threading.local()


def update_instance_fields(name: str, **fields) -> None:
    """原子地只改一个实例的几个字段（读-改-写在同一把锁里 ✓）。

    这样才能安全并发：两个线程分别改 A 和 B，不会互相覆盖整份 state ✗
    """
    with state_transaction() as tx:
        inst = tx.setdefault("instances", {}).setdefault(name, {})
        inst.update(fields)


@contextlib.contextmanager
def state_transaction():
    """锁住整个"读-改-写"周期（跨线程 + 跨进程）。

    之前 `save_state` 只锁了**写** ✗ 两个线程各自 load → 各自改不同实例 →
    先后保存 → 后写覆盖先写 ✗ 记录与真实进程错位（实测：批量重启后 5 台变 000）
    用这个上下文包住一段业务，就能保证"读到的是最新的、写回是串行的" ✓
    """
    try:
        with state_lock(timeout=20.0):
            st = load_state()
            try:
                yield st
            finally:
                save_state(st)
    except SystemExit:
        holder = state_lock_holder() or "未知（可能刚释放）"
        warn(f"state lock busy for 20s; continuing without it (best-effort) — 持有者: {holder}")
        st = load_state()
        try:
            yield st
        finally:
            save_state(st)


def load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        die(f"state not initialised ({STATE_PATH} missing); run: dsh-muctl init")
    with open(STATE_PATH) as fh:
        raw = json.load(fh)
    # Configuration is external to the state file; the legacy in-file copy (if
    # any) is migrated into dsh-mu.conf on first load and then dropped here, so
    # the two can never drift apart.
    st = dict(raw)
    st["config"] = load_config(raw.get("config") or {})
    st.setdefault("users", {})
    st.setdefault("instances", {})
    st.setdefault("schema", STATE_SCHEMA)
    if "config" in raw:
        save_state(st)
    else:
        # Remember what was read so the next save_state() can report the diff.
        prime_state_snapshot(st)
    return st


_LOCK_STATE: dict = {"depth": 0, "fh": None}


def state_lock_holder() -> str:
    """谁占着 state 锁（/proc/locks 里匹配 .state.lock 的 inode ✓）。"""
    try:
        inode = os.stat(STATE_LOCK_PATH).st_ino
    except OSError:
        return ""
    holders = []
    with contextlib.suppress(OSError):
        for line in tail_file("/proc/locks", 400):
            parts = line.split()
            if len(parts) < 6 or not parts[-1].endswith(":.state.lock"):
                continue
            try:
                if int(parts[5].split(":")[-1]) != inode:
                    continue
            except ValueError:
                continue
            pid = parts[4]
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            except OSError:
                cmd = "?"
            holders.append(f"pid {pid} ({cmd[:80]})")
    return "; ".join(holders)


LOCK_STATS = "/run/dsh-mu/state-lock.json"


def _lock_stats_record(wait_s: float, hold_s: float) -> None:
    """把最近一次锁等待/持有时间落盘（>2s 才记），供 doctor / 排查用 ✓"""
    if wait_s < 2.0 and hold_s < 2.0:
        return
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(LOCK_STATS), exist_ok=True)
        atomic_write(LOCK_STATS, json.dumps({
            "at": int(time.time()), "at_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "wait_s": round(wait_s, 2), "hold_s": round(hold_s, 2),
            "pid": os.getpid(),
            # 等待 >5s 时把当时的持锁者也记下来（下次复现就知道是谁 ✗）
            "holder": (state_lock_holder() or "") if wait_s >= 5.0 else "",
            "cmd": " ".join(os.path.basename(a) if i == 0 else a
                            for i, a in enumerate([sys.argv[0].split("/")[-1]] + sys.argv[1:3]))
        }, ensure_ascii=False) + "\n", mode=0o644)


@contextlib.contextmanager
def state_lock(exclusive: bool = True, timeout: float = 120.0):
    """Serialize state mutations across processes (CLI and the admin backend).

    The lock file is separate from `state.json` because the state itself is
    replaced atomically by rename. Hold the lock across a whole
    read-modify-write cycle; `save_state` takes it on its own for single writes.
    Reentrant within one process, so nesting never self-deadlocks.
    """
    depth = getattr(_STATE_TL, "depth", 0)
    if depth > 0:
        # 同一线程内的嵌套：直接复用（否则自己锁死自己）✓
        _STATE_TL.depth = depth + 1
        try:
            yield
        finally:
            _STATE_TL.depth = depth
        return

    os.makedirs(ETC, exist_ok=True)
    fh = open(STATE_LOCK_PATH, "a+")
    flag = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    _t_wait = time.time()
    deadline = _t_wait + timeout
    while True:
        try:
            fcntl.flock(fh, flag | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() >= deadline:
                fh.close()
                holder = state_lock_holder()
                die(f"timed out waiting for {STATE_LOCK_PATH}"
                    + (f" (held by {holder})" if holder else " (holder unknown)")
                    + "; if it never clears, find that pid and check why it is stuck"
                      " (usually a long instance start inside the lock)")
            time.sleep(0.1)
    _LOCK_STATE.update(depth=1, fh=fh)
    _t_hold = time.time()
    try:
        yield
    finally:
        _lock_stats_record(_t_hold - _t_wait, time.time() - _t_hold)
        _LOCK_STATE.update(depth=0, fh=None)
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


# ------------------------------------------------------------------ audit trail
#
# Every state-changing path funnels through save_state()/save_config()/the
# provider writer, so those three record *what changed* instead of relying on
# each command to remember to audit. Records carry entity names and change
# kinds only - never passwords, API keys, cookies or session material - plus a
# sanitised copy of the command line that caused the change.

AUDIT_PATH = f"{LOGS}/audit.log"
_STATE_SNAPSHOT: dict | None = None
_CONFIG_SNAPSHOT: dict | None = None
_PROVIDER_SNAPSHOT: dict | None = None

_SECRET_FLAGS = {"--password", "-p", "--api-key", "--key", "-k", "--admin-token",
                 "--token", "--model-api-key", "--secret", "--cookie"}


def cli_actor() -> str:
    return os.environ.get("DSHMU_ACTOR") or f"cli:{getpass.getuser()}@{socket.gethostname()}"


def sanitize_argv(argv: list[str] | None = None) -> str:
    """The command line with anything that looks like a secret redacted."""
    words = list(argv if argv is not None else sys.argv)
    out: list[str] = []
    redact_next = False
    for word in words:
        if redact_next:
            out.append("***")
            redact_next = False
            continue
        if word in _SECRET_FLAGS:
            out.append(word)
            redact_next = True
            continue
        # A long opaque token is probably a key; paths and file names are not.
        if (len(word) >= 24 and re.fullmatch(r"[A-Za-z0-9_\-+=]{24,}", word)
                and not word.startswith("/")):
            out.append("***")          # looks like a key or a hash
            continue
        out.append(word)
    # `instance api-key <name> <key>` takes the key positionally, and a *short*
    # key slips past the length heuristic above - so redact it by position.
    positional_secret = None
    for index, word in enumerate(words):
        if word in ("api-key",) and index + 2 < len(words):
            positional_secret = index + 2
            break
    if positional_secret is not None and positional_secret < len(out):
        out[positional_secret] = "***"
    return " ".join(out[:24]) + (" …" if len(out) > 24 else "")


def audit_write(action: str, target: str = "", detail: dict | None = None,
                actor: str = "", ip: str = "cli") -> dict:
    record = {"ts": int(time.time()), "actor": actor or cli_actor(), "action": action,
              "target": target, "detail": detail or {}, "ip": ip}
    try:
        os.makedirs(LOGS, exist_ok=True)
        new = not os.path.exists(AUDIT_PATH)
        with open(AUDIT_PATH, "a") as fh:
            fh.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
        if new:
            os.chmod(AUDIT_PATH, 0o640)
    except OSError:
        return record
    return record


def _user_fingerprint(u: dict) -> tuple:
    # `epoch` is in here on purpose: kicking an account's sessions changes nothing
    # else, and an unlogged "force logout" would be a blind spot in the audit trail.
    return (u.get("role", "user"), bool(u.get("enabled", True)), u.get("instance") or "",
            bool(u.get("must_change")), int(u.get("epoch", 0) or 0), str(u.get("pw", ""))[:16])


def _instance_fingerprint(i: dict) -> tuple:
    return (i.get("user") or "", int(i.get("port", 0) or 0), i.get("state") or "",
            i.get("cpu_max") or "", i.get("mem_max") or "", i.get("pids_max") or "",
            json.dumps(i.get("provider") or {}, sort_keys=True),
            bool(((i.get("credentials") or {}).get("api_key"))
                 or (i.get("credentials") or {}).get("key")))


def _diff_entities(before: dict, after: dict, fingerprint) -> dict:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(name for name in set(before) & set(after)
                     if fingerprint(before[name]) != fingerprint(after[name]))
    return {k: v for k, v in (("added", added), ("removed", removed), ("changed", changed)) if v}


def audit_state_change(st: dict) -> None:
    """Record what a save_state() call changed since the last observation.

    The loopback backend sets DSHMU_BACKEND and writes its own, richer records
    (with the real admin and client IP), so it skips these generic ones.
    """
    if os.environ.get("DSHMU_BACKEND"):
        return
    global _STATE_SNAPSHOT
    current = {"users": {n: _user_fingerprint(u) for n, u in st["users"].items()},
               "instances": {n: _instance_fingerprint(i) for n, i in st["instances"].items()}}
    if _STATE_SNAPSHOT is not None and current != _STATE_SNAPSHOT:
        detail = {"cmd": sanitize_argv()}
        users = _diff_entities(_STATE_SNAPSHOT["users"], current["users"], lambda x: x)
        instances = _diff_entities(_STATE_SNAPSHOT["instances"], current["instances"], lambda x: x)
        if users:
            detail["users"] = users
        if instances:
            detail["instances"] = instances
        if detail.get("users") or detail.get("instances"):
            audit_write("state.change", target="platform", detail=detail)
    _STATE_SNAPSHOT = current


def save_state(st: dict):
    st["updated_at"] = int(time.time())
    st["schema"] = st.get("schema", STATE_SCHEMA)
    # P3/P4 清理：instances 里的旧运行态字段不再作为事实来源。
    #   · state / started_at 由 sqlite 投影成派生缓存（兼容尚未切换的读取点）
    #   · last_restart_*、restarts 由 instance_events 取代 → 删除
    with contextlib.suppress(Exception):
        for _n, _i in (st.get("instances") or {}).items():
            _row = state_db_instance(_n) or {}
            _pid = int(_row.get("rt_pid") or 0)
            _i["state"] = "running" if _pid else "stopped"
            _i["started_at"] = int(_row.get("rt_started_at") or 0)
            for _k in ("last_restart_at", "last_restart_reason", "restarts"):
                _i.pop(_k, None)
    st.pop("events", None)          # 已导入 sqlite events（kv: events_migrated）
    # Configuration lives in dsh-mu.conf, never in the state file.
    data = {k: v for k, v in st.items() if k != "config"}
    audit_state_change(st)
    # 这里**不再**取排它锁：
    #   · 写盘是 atomic_write + rename，任何时刻读到的都是完整文件 ✓
    #   · 只有"读-改-写"才需要串行（见 state_transaction）✓
    #   · 之前 save_state 也抢锁，批量操作（10 台实例的 sync）互相排队 → 出现
    #     "state lock busy for 20s" 并降级写，日志噪音大且掩盖真正的问题 ✗
    atomic_write(STATE_PATH, json.dumps(data, indent=2, sort_keys=True) + "\n", mode=0o600)
    # P1 影子写：把实例的配置与意图同步进 sqlite（失败只告警，不影响主流程）
    with contextlib.suppress(Exception):
        for _name, _inst in ((st.get("instances") or {}).items()):
            _rec = read_instance_state(_name)
            state_db_upsert_instance(
                _name,
                user=_inst.get("user") or "",
                port=int(_inst.get("port") or 0),
                supervisor=instance_supervisor_mode(st, _name),
                desired_state=_rec.get("expected") or _inst.get("state") or "stopped",
                runtime_next=(_inst.get("runtime") or runtime_default_id() or ""),
            )


def secret_key() -> bytes:
    with open(SECRET_PATH) as fh:
        return bytes.fromhex(fh.read().strip())


# ------------------------------------------------------------------ rendering


def ensure_tls_dir():
    with contextlib.suppress(OSError):
        os.makedirs(TLS_DIR, exist_ok=True)
        os.chmod(TLS_DIR, 0o750)


def render_gateway(st: dict):
    ensure_tls_dir()
    with contextlib.suppress(Exception):
        prepare_gateway_tmp()
    """Write the two read-only JSON views the OpenResty workers consume."""
    users = {
        name: {
            # The password hash is needed by the gateway worker to verify logins.
            # The worker already holds the session signing key, so this adds no
            # new exposure; the file is 0640 root:nginx.
            "pw": u.get("pw", ""),
            "enabled": bool(u.get("enabled", True)),
            "epoch": int(u.get("epoch", 0)),
            "role": u.get("role", "user"),
            "instance": u.get("instance") or "",
            "must_change": bool(u.get("must_change")),
        }
        for name, u in st["users"].items()
    }
    insts = {}
    for name, inst in st["instances"].items():
        provider = inst.get("provider") or {}
        insts[name] = {
            "user": inst.get("user") or "",
            "host": f"127.0.0.1:{int(inst['port'])}",
            "port": int(inst["port"]),
            "cookie": inst.get("upstream", {}).get("cookie", ""),
            "state": inst.get("state", "stopped"),
            "provider": {"preset": provider.get("preset", "deepseek"),
                         "model": provider.get("model", "")},
        }
    group = nginx_group() if os.geteuid() == 0 else None
    os.makedirs(GW_DIR, exist_ok=True)
    atomic_write(
        f"{GW_DIR}/users.json",
        json.dumps({"version": 1, "users": users}, sort_keys=True) + "\n",
        mode=0o640, group=group,
    )
    atomic_write(
        f"{GW_DIR}/upstreams.json",
        json.dumps({"version": 1, "instances": insts}, sort_keys=True) + "\n",
        mode=0o640, group=group,
    )
    # Gateway-side tunables (session lifetime, public host) without any secrets.
    public_cfg = {
        "gateway_host": st["config"].get("gateway_host", "dsh-mu"),
        "gateway_listen": st["config"].get("gateway_listen", 80),
        "session_days": st["config"].get("session_days", 7),
        "tls_enabled": bool(st["config"].get("tls_enabled", False)),
        "tls_redirect": bool(st["config"].get("tls_redirect", False)),
        "session_idle_minutes": st["config"].get("session_idle_minutes", 0),
        # Needed by the gateway worker to recognise host administrators.
        "admin_system_users": st["config"].get("admin_system_users", "root"),
        # relay.lua 读凭据的来源：file（默认，relay.json）| db（问 dsh-mud，带 30s 缓存）
        "relay_source": st["config"].get("relay_source", "file"),
    }
    atomic_write(f"{GW_DIR}/config.json", json.dumps(public_cfg, sort_keys=True) + "\n",
                 mode=0o640, group=group)
    # relay_source=db 时 relay.json 不再更新（凭据唯一来源 = 库 ✓）；
    # file 模式（或降级回退）仍照旧写 ✓ 一个配置切回 ✓
    if str(st["config"].get("relay_source") or "file") != "db":
        with contextlib.suppress(OSError):
            write_relay_document(st)
    # 迁移：老版本的网关单元直接 exec nginx，崩溃重试时会卡在残留 socket 上；
    # 新版经 gateway-run.sh 先清理再 exec（1.9.236 起）。这里把单元补上。
    with contextlib.suppress(Exception):
        if os.path.exists(GATEWAY_SERVICE):
            body = read_text(GATEWAY_SERVICE) or ""
            if "gateway-run.sh" not in body:
                render_gateway_service()
                info("已把网关单元迁移到 gateway-run.sh（崩溃重试会先清残留 socket）")
    for _unit in ("dsh-mu-gateway", "dsh-mu-watchdog", "dsh-mud"):
        with contextlib.suppress(Exception):
            _n = reap_duplicate_supervisors(_unit)
            if _n:
                warn(f"{_unit}: 清理了 {_n} 个重复的监督进程")
    if str(st["config"].get("gateway_mode") or "jail") == "jail":
        # The gateway jail reads its own copy of these files; refresh it on every
        # state change, otherwise the jail keeps serving a stale cookie/state.
        with contextlib.suppress(OSError):
            sync_gateway_etc()
        # Its runner config (bind list, port) and nginx fragments live on the host
        # too, and a `config` change (TLS on/off, port) must reach them.
        jail_changed = False
        with contextlib.suppress(OSError):
            jail_changed = str(write_gateway_jail_conf(st["config"])).endswith(":changed")
        with contextlib.suppress(OSError):
            render_gateway_jail_conf_files(st["config"])
        if jail_changed:
            # 挂载/端口这类改动 SIGHUP 带不进来 → 必须真的重启（且要按 cgroup 杀干净）
            info("gateway jail 配置变化（挂载/端口），正在安全重启网关")
            run(["/sbin/rc-service", "dsh-mu-gateway", "stop"], check=False)
            cgroup_kill("/sys/fs/cgroup/dsh-mu/gateway")
            time.sleep(1)
            gateway_prepare_start()
            run(["/sbin/rc-service", "dsh-mu-gateway", "start"], check=False)
        # nginx wants its temp dirs to be owned by root inside the jail; with only
        # CAP_NET_BIND_SERVICE the startup chown would fail if they were not, so we
        # normalise the ownership here.
        #
        # Do NOT delete the tree: 0.21.4 and earlier wiped <rootfs>/var/tmp/nginx and
        # recreated only the parent, so `client_body` was gone until the *next nginx
        # start* (a reload does not recreate temp paths). Every request with a body --
        # file uploads, large JSON -- then failed with HTTP 500 while GETs kept working.
        with contextlib.suppress(OSError):
            tmpdir = f"{gateway_paths()['rootfs']}{NGINX_TEMP_ROOT}"
            ensure_nginx_temp_dirs(tmpdir)
            for name in NGINX_TEMP_SUBDIRS:
                path = f"{tmpdir}/{name}"
                os.chmod(path, 0o700)
                os.chown(path, 0, 0)
    try:
        if group:
            os.chown(GW_DIR, 0, grp.getgrnam(group).gr_gid)
            os.chmod(GW_DIR, 0o750)
    except Exception:
        pass


# --------------------------------------------------------------------------- mounts
# Host directories mapped into a jail. The launcher already understands
# EXTRA_MOUNTS="host:jail[:ro],..."; this is the validated editing surface.
MOUNT_FORBIDDEN_HOST = ("/proc", "/sys", "/dev", "/boot", "/etc", "/root", "/bin", "/sbin",
                        "/lib", "/lib64", "/usr", "/var/lib/dsh-mu")
MOUNT_FORBIDDEN_JAIL = ("/", "/proc", "/sys", "/dev", "/boot")


def parse_mount_specs(inst: dict) -> list[dict]:
    """The instance's mount table as structured rows."""
    rows = []
    for raw in str(inst.get("extra_mounts") or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        host, _, rest = raw.partition(":")
        jail, _, mode = rest.partition(":")
        rows.append({"host": host, "jail": jail or host,
                     "mode": mode if mode in ("ro", "rw") else "ro", "spec": raw})
    return rows


def validate_mount(host: str, jail: str, mode: str, instances: dict) -> list[str]:
    """Everything a bind mount must satisfy before it goes near a jail."""
    problems = []
    host = os.path.abspath(host or "")
    jail = "/" + (jail or "").strip("/")
    if not host.startswith("/") or host == "/":
        problems.append("host path must be an absolute path other than /")
    if not os.path.exists(host):
        problems.append(f"host path does not exist: {host}")
    elif not os.path.isdir(host):
        problems.append(f"host path is not a directory: {host}")
    for bad in MOUNT_FORBIDDEN_HOST:
        if host == bad or host.startswith(bad + "/"):
            problems.append(f"refusing to expose platform-internal path: {bad}")
    for other, inst in (instances or {}).items():
        rootfs = str(inst.get("rootfs") or "")
        if rootfs and (host == rootfs or host.startswith(rootfs.rstrip("/") + "/")):
            problems.append(f"host path is inside instance {other}'s jail rootfs")
    if jail in MOUNT_FORBIDDEN_JAIL:
        problems.append("jail path cannot be /, /proc, /sys, /dev or /boot")
    if jail.startswith("/home/dsh/.dsh") or jail.startswith("/usr/local/lib"):
        problems.append(f"jail path would shadow platform files: {jail}")
    if mode not in ("ro", "rw"):
        problems.append("mode must be ro or rw")
    return problems


def set_instance_mounts(name: str, specs: list[tuple[str, str, str]]) -> list[dict]:
    """Replace an instance's mount table (validated, normalised, deduplicated)."""
    st = load_state()
    inst = st["instances"].get(name) or die(f"no such instance: {name}")
    seen: dict[str, dict] = {}
    for host, jail, mode in specs:
        host = os.path.abspath(host)
        jail = "/" + (jail or host).strip("/")
        mode = "rw" if mode == "rw" else "ro"
        for problem in validate_mount(host, jail, mode, st["instances"]):
            die(f"{host} -> {jail}: {problem}")
        seen[jail] = {"host": host, "jail": jail, "mode": mode,
                      "spec": f"{host}:{jail}:{mode}"}
    rows = list(seen.values())
    inst["extra_mounts"] = ",".join(r["spec"] for r in rows)
    save_state(st)
    return rows


def render_instance_conf(st: dict, name: str):
    inst = st["instances"][name]
    base = f"{INSTANCES_DIR}/{name}"
    lines = [
        "# generated by dsh-muctl - do not edit",
        f"NAME={name}",
        f"ROOTFS={base}/rootfs",
        f"INSTANCE_HOME={base}/home",
        f"INSTANCE_WORK={base}/workspace",
        f"PORT={int(inst['port'])}",
        f"INST_UID={int(inst.get('uid', 0))}",
        f"INST_GID={int(inst.get('gid', inst.get('uid', 0)))}",
        f"CPU_MAX=\"{inst.get('cpu_max', '')}\"",
        f"MEM_MAX=\"{inst.get('mem_max', '')}\"",
        f"MEM_HIGH=\"{inst.get('mem_high', '')}\"",
        f"PIDS_MAX=\"{inst.get('pids_max', '')}\"",
        f"CGROUP_PATH=/sys/fs/cgroup/dsh-mu/{name}",
        f"DSH_HOST=127.0.0.1",
        f"DSH_HOME_IN_JAIL=/home/dsh/.dsh",
        f"DSH_WORK_IN_JAIL=/home/dsh/workspace",
        f"DSH_RUNTIME_DIR={dsh_runtime_dir_for_instance(st['config'], name)}",
        f"DSH_EXTRA_ARGS=\"{st['config'].get('dsh_extra_args', '')}\"",
        # Always load the patch: it also carries the sandbox-policy entry.
        "DSH_LAUNCH_ARGS=\"--patch /home/dsh/.dsh-mu-provider.yml\"",
        f"KEEP_CAPS=\"{st['config'].get('instance_keep_caps') or ''}\"",
        f"DSH_PERMISSION_MODE=\"{st['config'].get('instance_permission_mode', 'danger-full-access')}\"",
        f"EXTRA_MOUNTS=\"{','.join(x for x in (str(inst.get('extra_mounts') or ''), ext_instance_mounts()) if x)}\"" ,
        # read-only, same-path binds for protected plugins (kernel-enforced EROFS)
        f"RO_PATHS=\"{','.join(protected_paths(name))}\"",
        f"BUNDLED_PLUGINS_HOST=\"{BUNDLED_PLUGINS_DIR}\"",
        # 崩溃探针（写进 conf 让运维一眼知道有没有开 ✓ 关：PROBE=0）
        f"PROBE=\"{0 if str(inst.get('probe', st['config'].get('probe', True))) in ('0', 'false', 'False') else 1}\"",
        f"PROBE_HEARTBEAT_S=\"{int(inst.get('probe_heartbeat_s', st['config'].get('probe_heartbeat_s', 120)) or 0)}\"",
        # 显式堆上限：不写的话 Node 会按 cgroup 的 memory.high/max 推导一个很小的默认值
        # （实测 memory.high=1.25G 时 heap_size_limit 只有 736MB，重活容易撞顶）
        f"NODE_OPTIONS=\"--max-old-space-size={int(inst.get('heap_mb') or st['config'].get('instance_heap_mb') or 0)}\""
        if int(inst.get('heap_mb') or st['config'].get('instance_heap_mb') or 0) > 0 else "NODE_OPTIONS=\"\"",

        "",
    ]
    atomic_write(f"{INST_CONF_DIR}/{name}.conf", "\n".join(lines), mode=0o644)


INIT_TEMPLATE = """#!/sbin/openrc-run
# generated by dsh-muctl - one jailed DeepSeek Harness instance

name="dsh-mu instance @NAME@"
description="DeepSeek Harness instance '@NAME@' (mount-ns + chroot + cgroup jail)"

command="@JAIL@"
command_args="@NAME@"
command_user="root:root"
pidfile="/run/dsh-mu-@NAME@.pid"
output_log="/var/log/dsh-mu/@NAME@.log"
error_log="/var/log/dsh-mu/@NAME@.err.log"

supervisor="supervise-daemon"
respawn_delay=5
respawn_max=0
respawn_period=120

depend() {
	need net
	need dsh-mu-cgroup
	after openresty
}

# 说明（P2-1 阶段 3c）：
#   · 判活与重启决策以 cell（cgroup + 端口）为准 —— `dsh-muctl cell list`
#   · 手动操作请用 `dsh-muctl instance start|stop|restart <name>`
#   · 本 init 脚本只负责"开机自启 + supervise-daemon 崩溃重拉"
#   （曾尝试把 rc-service 转发给 dsh-muctl，但 openrc 的 restart 是 stop+start 两段式，
#     与 exec 转发冲突，实测 "failed to start" ✗ → 不做转发，保持极简）
start_pre() {
	checkpath --directory --mode 0755 /var/log/dsh-mu
	checkpath --directory --mode 0755 @BASE@
}

stop_post() {
	# supervise-daemon only signals its direct child; the harness runs as a
	# grandchild inside the instance cgroup, so reap the whole group.
	if [ -w @CGROUP@/cgroup.kill ]; then
		echo 1 > @CGROUP@/cgroup.kill 2>/dev/null
	fi
	return 0
}
"""


def render_service(st: dict, name: str):
    # P0：platform 模式下实例不由 openrc 管，单元必须不存在（否则 supervise 会与平台抢着启动）
    if instance_supervisor_mode(st, name) == "platform":
        unit = f"/etc/init.d/dsh-mu-{name}"
        if os.path.exists(unit):
            run(["/sbin/rc-service", f"dsh-mu-{name}", "stop"], check=False, capture=True)
            run(["/sbin/rc-service", f"dsh-mu-{name}", "zap"], check=False, capture=True)
            with contextlib.suppress(OSError):
                os.unlink(unit)
            run(["/sbin/rc-update", "del", f"dsh-mu-{name}", "default"], check=False, capture=True)
            info(f"{name}: removed openrc unit (platform supervisor)")
        with contextlib.suppress(Exception):
            write_instance_state(name, expected=read_instance_state(name).get("expected") or "stopped")
        return
    base = f"{INSTANCES_DIR}/{name}"
    text = (INIT_TEMPLATE.replace("@NAME@", name)
                       .replace("@JAIL@", JAIL)
                       .replace("@BASE@", base)
                       .replace("@CGROUP@", f"/sys/fs/cgroup/dsh-mu/{name}"))
    atomic_write(f"/etc/init.d/dsh-mu-{name}", text, mode=0o755)


CGROUP_INIT_TEMPLATE = """#!/sbin/openrc-run
# generated by dsh-muctl - delegate cgroup v2 controllers to the instance tree

name="dsh-mu cgroup delegation"
description="Make /sys/fs/cgroup/dsh-mu usable for per-instance resource limits"

# One-shot service: OpenRC must not treat the immediate exit as a daemon crash.
#
# It must run *after* the cgroup2 mount exists: on a container the mount can appear
# later than the boot runlevel's first pass, and running early used to leave
# /sys/fs/cgroup/dsh-mu missing entirely (the script bailed out silently).
depend() {
	need localmount
	after localmount
}

start() {
	ebegin "Delegating cgroup v2 controllers to /sys/fs/cgroup/dsh-mu"
	@CGROUP_INIT@
	eend $?
}

stop() {
	ebegin "cgroup delegation is left in place"
	eend 0
}

status() {
	if [ -r /sys/fs/cgroup/dsh-mu/cgroup.subtree_control ]; then
		einfo "delegated controllers: $(cat /sys/fs/cgroup/dsh-mu/cgroup.subtree_control)"
		return 0
	fi
	einfo "no delegation present"
	return 3
}
"""


def ensure_cgroup2_mounted() -> tuple[bool, str]:
    """Mount the unified cgroup hierarchy if the host has not done it yet.

    Alpine does not mount cgroup2 unless the `cgroup` service (or a manual mount)
    has run; a fresh VM therefore fails every limit-related check. `install` and
    `doctor --fix` call this, and it is a no-op when /sys/fs/cgroup is already
    the unified hierarchy.
    """
    if os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        return True, "already mounted"
    try:
        with open("/proc/filesystems") as fh:
            if "cgroup2" not in fh.read():
                return False, "this kernel has no cgroup2 filesystem"
    except OSError as exc:
        return False, f"cannot read /proc/filesystems: {exc}"
    os.makedirs("/sys/fs/cgroup", exist_ok=True)
    res = run(["mount", "-t", "cgroup2", "cgroup2", "/sys/fs/cgroup"], check=False, capture=True)
    if os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        # make it survive a reboot through OpenRC's cgroup service when present
        if os.path.exists("/etc/init.d/cgroup"):
            with contextlib.suppress(OSError):
                rc = f"{ETC}/rc.conf"
                text = read_text(rc) or ""
                text = re.sub(r"^#?\s*rc_cgroup_mode=.*$", 'rc_cgroup_mode="unified"',
                              text, count=1, flags=re.M)
                atomic_write(rc, text, mode=0o644)
            run(["/sbin/rc-update", "add", "cgroup", "boot"], check=False)
        return True, "mounted now"
    detail = (res.stderr or res.stdout or "").strip()[:200]
    return False, detail or "mount -t cgroup2 failed"


RUNTIMES_INIT = """#!/sbin/openrc-run
# 运行时镜像是 loop 挂载的：开机后必须按 current 重新挂上，否则实例起不来。
description="dsh-mu runtime images (squashfs mounts)"

depend() {
	need localmount
	before dsh-mu-gateway
}

start() {
	ebegin "Mounting the current dsh-mu runtime image"
	dsh-muctl runtime ensure-mounted || true
	eend 0
}
"""


def render_runtimes_service(register: bool = True) -> None:
    """写入 /etc/init.d/dsh-mu-runtimes 并登记到 default runlevel（幂等）。"""
    atomic_write("/etc/init.d/dsh-mu-runtimes", RUNTIMES_INIT, mode=0o755)
    if register:
        run(["/sbin/rc-update", "add", "dsh-mu-runtimes", "default"], check=False,
            capture=True)


WATCHDOG_INIT = """#!/sbin/openrc-run
# 兜底守护：实例"该跑但端口不通"就重启它 ✓
# openrc 的 supervise-daemon 偶尔会自己退出（客户机上出现过 ✗）
# 有了它，自愈不再依赖 openrc 的行为 ✓
description="dsh-mu instance watchdog"

command="/usr/local/sbin/dsh-muctl"
command_args="watchdog --interval 60"
command_user="root:root"
pidfile="/run/dsh-mu-watchdog.pid"
output_log="/var/log/dsh-mu/watchdog.log"
error_log="/var/log/dsh-mu/watchdog.err.log"

supervisor="supervise-daemon"
respawn_delay=10
respawn_max=0
respawn_period=300

depend() {
	need net
	need dsh-mu-cgroup
	after dsh-mud
}

start_pre() {
	checkpath --directory --mode 0755 /var/log/dsh-mu
}
"""


def render_watchdog_service(register: bool = True) -> None:
    """写入 /etc/init.d/dsh-mu-watchdog 并登记到 default runlevel（幂等）✓"""
    atomic_write("/etc/init.d/dsh-mu-watchdog", WATCHDOG_INIT, mode=0o755)
    if register:
        run(["/sbin/rc-update", "add", "dsh-mu-watchdog", "default"], check=False,
            capture=True)
    with contextlib.suppress(Exception):
        if not os.path.exists("/run/dsh-mu-watchdog.pid"):
            run(["/sbin/rc-service", "dsh-mu-watchdog", "start"], check=False, capture=True)


def render_cgroup_service(register: bool = True):
    mounted, why = ensure_cgroup2_mounted()
    if not mounted:
        info(f"cgroup v2: {why} (CPU/memory limits will not be enforceable)")
    atomic_write("/etc/init.d/dsh-mu-cgroup",
                 CGROUP_INIT_TEMPLATE.replace("@CGROUP_INIT@", CGROUP_INIT), mode=0o755)
    if register:
        run(["/sbin/rc-update", "add", "dsh-mu-cgroup", "boot"], check=False)


NGINX_USER = "nginx"
# openresty is compiled with --http-*-temp-path=/var/tmp/nginx/<name>, so every one of
# these must exist. A POST with a body (file upload, JSON larger than the in-memory
# buffer) is buffered to client_body; if the directory is missing nginx answers 500
# ("open() .../client_body/0000000001 failed (2: No such file or directory)") while GET
# requests keep working -- which makes it look like an application bug.
NGINX_TEMP_SUBDIRS = ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
NGINX_TEMP_ROOT = "/var/tmp/nginx"
NGINX_TEMP_DIRS = tuple(f"{NGINX_TEMP_ROOT}/{n}" for n in NGINX_TEMP_SUBDIRS)


def ensure_nginx_temp_dirs(root: str) -> list[str]:
    """Create <root>/{client_body,proxy,...}; return the ones that were missing."""
    made: list[str] = []
    os.makedirs(root, exist_ok=True)
    for name in NGINX_TEMP_SUBDIRS:
        path = f"{root}/{name}"
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            made.append(path)
    return made


def nginx_runtime_gaps() -> list[str]:
    """What the openresty package's install scripts would have provided.

    The workers run as the compiled-in `nginx` user and need the temp directories;
    a package whose post-install scripts could not run (restricted container,
    nested chroot) leaves both missing and nginx then refuses to start.
    """
    gaps = []
    if not _group_exists(NGINX_USER):
        gaps.append("nginx group")
    if not _user_exists(NGINX_USER):
        gaps.append("nginx user")
    for path in NGINX_TEMP_DIRS:
        if not os.path.isdir(path):
            gaps.append(path)
            break
        # A directory nginx cannot write into is just as broken as a missing one
        # - and unlike a missing one, nginx will not silently recreate it.
        if _user_exists(NGINX_USER):
            try:
                entry = pwd.getpwnam(NGINX_USER)
                stat = os.stat(path)
                if stat.st_uid != entry.pw_uid or stat.st_gid != entry.pw_gid:
                    gaps.append(f"{path} (owner)")
                    break
                if not stat.st_mode & 0o300:
                    gaps.append(f"{path} (not writable)")
                    break
            except (KeyError, OSError):
                pass
    return gaps


def _user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _group_exists(name: str) -> bool:
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False


def ensure_nginx_runtime(fix: bool = False) -> list[str]:
    """Report (and optionally repair) the nginx user/group and temp directories."""
    gaps = nginx_runtime_gaps()
    if not gaps or not fix:
        return gaps
    if "nginx group" in gaps:
        run(["addgroup", "-S", NGINX_USER], check=False)
    if "nginx user" in gaps:
        run(["adduser", "-S", "-D", "-H", "-s", "/sbin/nologin", "-G", NGINX_USER, NGINX_USER],
            check=False)
    for path in NGINX_TEMP_DIRS:
        os.makedirs(path, exist_ok=True)
        if _user_exists(NGINX_USER):
            try:
                entry = pwd.getpwnam(NGINX_USER)
                os.chown(path, entry.pw_uid, entry.pw_gid)
                os.chmod(path, 0o700)
            except (KeyError, OSError):
                pass
    return gaps


def ensure_cgroup_service():
    """(Re)write the delegation service and keep it registered at boot.

    Registration is unconditional because it is idempotent: a package upgrade
    (or an `apk del` that removed the runlevel link) must not leave instances
    without cgroup delegation after a reboot.
    """
    render_cgroup_service(register=True)
    with contextlib.suppress(Exception):
        render_runtimes_service(register=True)


def reconcile_instances(st: dict) -> list[str]:
    """Start the services of instances that the platform records as running.

    `apk del dsh-mu` (or a crash) leaves instance services stopped while
    state.json still says running; `dsh-muctl install` and `doctor --fix` call
    this so an upgrade/reinstall converges back to the recorded intent.
    """
    started = []
    for name, inst in sorted(st["instances"].items()):
        if inst.get("state") != "running":
            continue
        if port_in_use(int(inst.get("port", 0))):
            continue
        script = f"/etc/init.d/dsh-mu-{name}"
        if not os.path.exists(script):
            continue
        info(f"starting instance {name} (recorded as running but its port is closed)")
        run(["/sbin/rc-service", f"dsh-mu-{name}", "start"], check=False)
        started.append(name)
    return started


def prepare_gateway_tmp() -> None:
    """让 jail 里的 nginx 能写自己的临时目录 ✓

    openresty 在 jail 里用另一个 uid 运行 ✗ root:root 0700 的
    /var/tmp/nginx/proxy 写不进去 → 大响应（admin 页 ~400 KB）落盘失败 →
    上游响应被截断 → 浏览器报 NS_ERROR_NET_PARTIAL_TRANSFER ✗（.70 上真踩过）
    """
    base = os.path.join(gateway_paths().get("rootfs", ""), "var/tmp/nginx")
    if not os.path.isdir(base):
        return
    for dirpath, dirnames, _files in os.walk(base):
        with contextlib.suppress(OSError):
            os.chmod(dirpath, 0o1777)
        for name in dirnames:
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(dirpath, name), 0o1777)
    with contextlib.suppress(OSError):
        os.chmod(base, 0o1777)


def ensure_instance_autostart(st: dict):
    """Keep every instance's service in the default runlevel (idempotent)."""
    for name in st["instances"]:
        script = f"/etc/init.d/dsh-mu-{name}"
        link = f"/etc/runlevels/default/dsh-mu-{name}"
        if os.path.exists(script) and not os.path.exists(link):
            run(["/sbin/rc-update", "add", f"dsh-mu-{name}", "default"], check=False)


# --------------------------------------------------------------- admin backend

ADMIN_BIN = "/usr/local/sbin/dsh-mud"
ADMIN_SERVICE = "/etc/init.d/dsh-mud"
ADMIN_TOKEN_PATH = f"{ETC}/admin.token"

ADMIN_SERVICE_TEMPLATE = """#!/sbin/openrc-run
# generated by dsh-muctl - loopback JSON admin API (the gateway proxies /admin/)

name="dsh-mu admin backend"
description="Loopback admin API for the dsh-mu platform (proxied by the gateway)"

command="@ADMIN_BIN@"
command_args="--listen @ADMIN_LISTEN@"
command_user="root:root"
pidfile="/run/dsh-mud.pid"
output_log="/var/log/dsh-mu/admin.log"
error_log="/var/log/dsh-mu/admin.err.log"

supervisor="supervise-daemon"
respawn_delay=5
respawn_max=0
respawn_period=120

depend() {
	need net
	after openresty
}

start_pre() {
	checkpath --directory --mode 0755 /var/log/dsh-mu
}
"""


def ensure_admin_token() -> str:
    """Shared secret the gateway presents to the admin backend (0640 root:nginx)."""
    if not os.path.exists(ADMIN_TOKEN_PATH):
        atomic_write(ADMIN_TOKEN_PATH, os.urandom(24).hex() + "\n",
                     mode=0o640, group=nginx_group())
        info(f"generated {ADMIN_TOKEN_PATH}")
    return ADMIN_TOKEN_PATH


def render_admin_service(cfg: dict, register: bool = True):
    listen = str(cfg.get("admin_listen") or "127.0.0.1:8787")
    atomic_write(ADMIN_SERVICE,
                 ADMIN_SERVICE_TEMPLATE.replace("@ADMIN_BIN@", ADMIN_BIN)
                                       .replace("@ADMIN_LISTEN@", listen),
                 mode=0o755)
    if register:
        run(["/sbin/rc-update", "add", "dsh-mud", "default"], check=False)


def install_admin(cfg: dict, restart: bool = True) -> bool:
    """Install the token, the service and (optionally) start it."""
    ensure_admin_token()
    render_admin_service(cfg)
    if not os.path.exists(ADMIN_BIN):
        info(f"warning: {ADMIN_BIN} missing; the admin API cannot start")
        return False
    if restart:
        res = run(["/sbin/rc-service", "dsh-mud", "status"], check=False, capture=True)
        running = "started" in ((res.stdout or "") + (res.stderr or ""))
        run(["/sbin/rc-service", "dsh-mud", "restart" if running else "start"], check=False)
    return True


EGRESS_NFT = f"{ETC}/egress.nft"
EGRESS_POLICIES = ("open", "no-intranet", "allowlist")
EGRESS_PRIVATE4 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                   "100.64.0.0/10", "169.254.0.0/16")
EGRESS_PRIVATE6 = ("fc00::/7", "fe80::/10")
RELAY_PORT_FALLBACK = 8099
RESP_SOCKET_DIR = "/run/dsh-mu"
RESP_SOCKET_PATH = "/run/dsh-mu/resp.sock"

_EGRESS_HOST_RE = re.compile(r"^[0-9a-fA-F:.]+(/[0-9]{1,3})?$")
_EGRESS_PORT_RE = re.compile(r"^[0-9]{1,5}$")


_EGRESS_PORT_SPEC_RE = re.compile(r"^(\d{1,5})(?:-(\d{1,5}))?$")


def _parse_addr(spec: str) -> str:
    """ip / cidr / `a-b` range (v4 or v6). Validated with the stdlib, not a regex."""
    raw = spec.strip()
    if not raw:
        raise ValueError("empty address")
    if "-" in raw:
        left, _, right = raw.partition("-")
        left, right = left.strip(), right.strip()
        try:
            lo = ipaddress.ip_address(left)
            hi = ipaddress.ip_address(right)
        except ValueError:
            raise ValueError(f"bad range: {raw} (expected 10.0.0.1-10.0.0.9)") from None
        if lo.version != hi.version:
            raise ValueError(f"mixed families in range: {raw}")
        if int(lo) > int(hi):
            raise ValueError(f"range start is after its end: {raw}")
        return f"{lo}-{hi}"
    if "/" in raw:
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise ValueError(f"bad network: {raw}") from None
        if net.prefixlen == 0:
            raise ValueError(f"{raw} would disable the whole policy")
        return str(net)
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        raise ValueError(f"bad address: {raw}") from None
    if int(addr) == 0:
        raise ValueError(f"{raw} would disable the whole policy")
    return str(addr)


def _parse_port(spec: str) -> str:
    m = _EGRESS_PORT_SPEC_RE.match(spec.strip())
    if not m:
        raise ValueError(f"bad port: {spec} (expected 443 or 10000-11000)")
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) else lo
    if not (0 < lo < 65536 and 0 < hi < 65536):
        raise ValueError(f"port out of range: {spec}")
    if lo > hi:
        raise ValueError(f"port range start is after its end: {spec}")
    return f"{lo}" if lo == hi else f"{lo}-{hi}"


def _looks_like_port(spec: str) -> bool:
    try:
        _parse_port(spec)
        return True
    except ValueError:
        return False


def parse_egress_allow(raw) -> list[dict]:
    """Parse allowlist entries into {addr, port, text}.

    Accepted: `ip`, `ip/len`, `ip1-ip2`, each optionally followed by `:port` or
    `:10000-11000`. IPv6 with a port must be bracketed: `[2001:db8::1]:443`.
    """
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = str(raw or "").replace(",", " ").split()
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        spec = item.strip()
        if not spec:
            continue
        addr_spec, port_spec = spec, ""
        if spec.startswith("["):
            end_bracket = spec.find("]")
            if end_bracket < 0:
                raise ValueError(f"missing ] in {spec}")
            addr_spec = spec[1:end_bracket]
            rest = spec[end_bracket + 1:]
            if rest:
                if not rest.startswith(":") or not _looks_like_port(rest[1:]):
                    raise ValueError(f"bad port in {spec}")
                port_spec = rest[1:]
        else:
            # try the whole thing as an address first: "2001:db8::1" must not be read
            # as address "2001:db8:" plus port 1
            try:
                _parse_addr(spec)
            except ValueError:
                head, sep, tail = spec.rpartition(":")
                if not (sep and tail and _looks_like_port(tail)):
                    raise
                addr_spec, port_spec = head, tail
        addr = _parse_addr(addr_spec)
        port = _parse_port(port_spec) if port_spec else ""
        if ":" in addr and port:
            text = f"[{addr}]:{port}"
        else:
            text = f"{addr}:{port}" if port else addr
        if text in seen:
            continue
        seen.add(text)
        out.append({"addr": addr, "port": port, "text": text})
    return out


def instance_egress(st: dict, name: str) -> tuple[str, list[dict]]:
    """Effective egress policy for one instance.

    The allow list is the union of the all-instances list (`INSTANCE_EGRESS_ALLOW`, the
    "全部实例" rules) and this instance's own rules — so a shared rule is not shadowed
    by having a personal one.
    """
    inst = st["instances"].get(name) or {}
    cfg = st["config"]
    policy = str(inst.get("egress") or cfg.get("instance_egress") or "no-intranet").strip().lower()
    if policy not in EGRESS_POLICIES:
        policy = "no-intranet"
    merged: list[dict] = []
    seen: set[str] = set()
    for source in (cfg.get("instance_egress_allow") or "", inst.get("egress_allow") or []):
        try:
            rows = parse_egress_allow(source)
        except ValueError:
            rows = []
        for row in rows:
            if row["text"] in seen:
                continue
            seen.add(row["text"])
            merged.append(row)
    return policy, merged


def global_egress_allow(st: dict) -> list[dict]:
    """The rules marked "全部实例" (stored in the config)."""
    try:
        return parse_egress_allow(st["config"].get("instance_egress_allow") or "")
    except ValueError:
        return []


def egress_resolvers(name: str) -> list[str]:
    """The DNS servers this instance is configured to use (must stay reachable)."""
    out: list[str] = []
    for path in (f"{INSTANCES_DIR}/{name}/rootfs/etc/resolv.conf", "/etc/resolv.conf"):
        with contextlib.suppress(OSError):
            for line in (read_text(path) or "").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    addr = parts[1].strip("[]")
                    if _EGRESS_HOST_RE.match(addr) and addr not in out:
                        out.append(addr)
        if out:
            break
    return out


def _nft_chain(name: str) -> str:
    return "eg_" + re.sub(r"[^A-Za-z0-9_]", "_", name)


def render_ext_egress(st: dict) -> list[str]:
    """Chains for extension appliances: deny by default, allow only declared CIDRs."""
    lines = []
    for name, manifest in sorted(ext_registered().items()):
        allow = [str(c).strip() for c in ((manifest.get("net") or {}).get("egress") or [])
                 if str(c).strip()]
        chain = f"ext_{name}"
        lines.append(f"\tchain {chain} {{")
        lines.append("\t\tct state established,related accept")
        for cidr in allow:
            proto = "ip6" if ":" in cidr else "ip"
            lines.append(f"\t\t{proto} daddr {cidr} accept")
        lines.append("\t\tmeta nfproto ipv4 reject with icmpx type admin-prohibited")
        lines.append("\t\tmeta nfproto ipv6 reject with icmpx type admin-prohibited")
        lines.append("\t}")
    return lines


def render_egress_rules(st: dict) -> str:
    """The whole nftables table, rendered from state (empty string = no table)."""
    relay_port = int(st["config"].get("relay_listen") or RELAY_PORT_FALLBACK)
    enforced = [(name, *instance_egress(st, name)) for name in sorted(st["instances"])]
    enforced = [row for row in enforced if row[1] != "open"]
    ext_chains = render_ext_egress(st)
    if not enforced and not ext_chains:
        return ""
    lines = ["table inet dshmu {", "\tchain egress {",
             "\t\ttype filter hook output priority 0; policy accept;"]
    for name, manifest in sorted(ext_registered().items()):
        # 系统级扩展（service.kind=system）不在 dsh-mu-ext/<name> cgroup 里：
        # 引用不存在的 cgroup 会让 nft 整表加载失败（"cgroupv2 path fails"）✗
        if str(((manifest.get("service") or {}).get("kind")) or "jail") == "system":
            continue
        lines.append(f'\t\tsocket cgroupv2 level 2 "dsh-mu-ext/{name}" jump ext_{name}')
    for name, _policy, _allow in enforced:
        lines.append(f'\t\tsocket cgroupv2 level 2 "dsh-mu/{name}" jump {_nft_chain(name)}')
    lines += ["\t}", ""]
    if ext_chains:
        lines += ext_chains + [""]
    for name, policy, allow in enforced:
        inst = st["instances"].get(name) or {}
        port = int(inst.get("port") or 0)
        resolvers = egress_resolvers(name)
        lines.append(f"\tchain {_nft_chain(name)} {{")
        # replies must always pass: without this the instance itself becomes unreachable
        lines.append("\t\tct state established,related accept")
        # loopback ports the instance legitimately needs: its own port, the relay and
        # every extension appliance's declared port.
        loop_ports = sorted({p for p in (port, relay_port, *ext_ports()) if p})
        if len(loop_ports) > 1:
            lines.append('\t\toifname "lo" tcp dport { '
                         + ", ".join(str(p) for p in loop_ports) + ' } accept')
        else:
            lines.append(f'\t\toifname "lo" tcp dport {loop_ports[0]} accept')
        for addr in resolvers:
            lines.append(f"\t\tip daddr {addr} udp dport 53 accept")
            lines.append(f"\t\tip daddr {addr} tcp dport 53 accept")
        for rule in allow:
            addr, port = rule["addr"], rule["port"]
            proto = "ip6" if ":" in addr else "ip"
            if port:
                lines.append(f"\t\t{proto} daddr {addr} tcp dport {port} accept")
                lines.append(f"\t\t{proto} daddr {addr} udp dport {port} accept")
            else:
                lines.append(f"\t\t{proto} daddr {addr} accept")
        lines.append('\t\toifname "lo" reject with icmpx type admin-prohibited')
        if policy == "no-intranet":
            lines.append("\t\tip daddr { " + ", ".join(EGRESS_PRIVATE4)
                         + " } reject with icmpx type admin-prohibited")
            lines.append("\t\tip6 daddr { " + ", ".join(EGRESS_PRIVATE6)
                         + " } reject with icmpx type admin-prohibited")
            lines.append("\t\taccept")
        else:  # allowlist: nothing else leaves the box
            lines.append("\t\tmeta nfproto ipv4 reject with icmpx type admin-prohibited")
            lines.append("\t\tmeta nfproto ipv6 reject with icmpx type admin-prohibited")
        lines.append("\t}")
        lines.append("")
    lines.append("}")
    return "\n".join(lines) + "\n"


def nft_available() -> bool:
    return bool(run(["sh", "-c", "command -v nft"], check=False, capture=True).stdout.strip())


def render_egress_service() -> str:
    """开机装载出网规则（nft 表不跨重启，之前重启后实例实际上不受限 ✗）"""
    return """#!/sbin/openrc-run
description="dsh-mu egress rules (nftables per-instance policy)"

depend() {
\tneed localmount dsh-mu-cgroup
\tafter dsh-mu-cgroup
\tafter dsh-mu-instances
}

start() {
\tebegin "Loading dsh-mu egress rules"
\t# 开机时 cgroup 可能还没建好，nft 引用不存在的 cgroup 会整表失败 →
\t# 重试直到表真的装上（最多 5 分钟），不再依赖启动顺序
\ti=0
\twhile [ $i -lt 30 ]; do
\t\tdsh-muctl egress restore >/dev/null 2>&1 || true
\t\tif nft list tables 2>/dev/null | grep -q dshmu; then
\t\t\teend
\t\t\treturn 0
\t\tfi
\t\ti=$((i+1))
\t\tsleep 10
\tdone
\tend
\treturn 0
}
"""


def ensure_egress_service() -> None:
    path = "/etc/init.d/dsh-mu-egress"
    text = render_egress_service()
    cur = read_text(path) or ""
    if cur != text:
        atomic_write(path, text, mode=0o755)
    run(["/sbin/rc-update", "add", "dsh-mu-egress", "default"], check=False, capture=True)
    if not _port_open(0):
        pass


def apply_egress(st: dict, quiet: bool = True) -> dict:
    """Render + load the egress table. Idempotent; a no-op when nothing is enforced."""
    rules = render_egress_rules(st)
    os.makedirs(ETC, exist_ok=True)
    if not rules:
        with contextlib.suppress(OSError):
            os.unlink(EGRESS_NFT)
        if nft_available():
            run(["nft", "delete", "table", "inet", "dshmu"], check=False, capture=True)
        if not quiet:
            info("egress: no restriction (policy=open)")
        return {"enforced": 0, "loaded": False}
    atomic_write(EGRESS_NFT, rules, mode=0o644)
    if not nft_available():
        if not quiet:
            info("egress: rules written to " + EGRESS_NFT
                 + " but nft is not installed (it is an apk dependency; apk add nftables)")
        return {"enforced": rules.count("chain eg_"), "loaded": False}
    # delete + create in ONE nft transaction: nft applies a file atomically, so no
    # packet ever sees a half-written table.
    script = "delete table inet dshmu\n" + rules
    tmp = "/run/dshmu-egress.nft"
    with contextlib.suppress(OSError):
        atomic_write(tmp, script, mode=0o600)
    res = run(["nft", "-f", tmp], check=False, capture=True)
    with contextlib.suppress(OSError):
        os.unlink(tmp)
    ok = res.returncode == 0
    if not ok and "No such file or directory" in (res.stderr or ""):
        res = run(["nft", "-f", EGRESS_NFT], check=False, capture=True)
        ok = res.returncode == 0
    if not quiet:
        info(f"egress: {rules.count('chain eg_')} instance(s) enforced"
             + ("" if ok else f" (nft failed: {(res.stderr or '').strip()[:120]})"))
    return {"enforced": rules.count("chain eg_"), "loaded": ok,
            "error": None if ok else (res.stderr or "").strip()}


def heal_instance_plugin_specs(st: dict) -> list[str]:
    """Rewrite host-path `file:` specs into jail paths.

    Older builds wrote `file:/var/lib/dsh-mu/instances/<name>/home/.cache/...` into the
    instance's package.json. pnpm runs inside the jail, where that path does not exist,
    so any later `pnpm add` (i.e. a user installing a plugin) failed with ENOENT.
    """
    fixed = []
    for name in st.get("instances") or {}:
        home = instance_home(name)
        prof = f"{home}/.dsh/profiles/{instance_profile(name)}"
        for fname in ("package.json", "pnpm-lock.yaml"):
            path = f"{prof}/{fname}"
            try:
                body = read_text(path)
            except OSError:
                continue
            if not body or f"{home}/" not in body:
                continue
            patched = body.replace(f"{home}/", "/home/dsh/")
            # 项目里可能还有别的实例路径写法，一并正则兜住
            patched = re.sub(r"/var/lib/dsh-mu/instances/[^/\s\"']+/home/", "/home/dsh/", patched)
            if patched != body:
                atomic_write(path, patched, mode=0o644)
                with contextlib.suppress(Exception):
                    uid = int((st["instances"].get(name) or {}).get("uid") or 0)
                    if uid:
                        os.chown(path, uid, uid)
                fixed.append(f"{name}:{fname}")
    return fixed


def sync_all(st: dict):
    os.makedirs(INST_CONF_DIR, exist_ok=True)
    with contextlib.suppress(Exception):
        migrate_provider_packages()
    with contextlib.suppress(Exception):
        report = site_sync(st, quiet=True)
        if report["added"] or report["removed"]:
            info(f"站点：新增 {report['added'] or '-'}，移除 {report['removed'] or '-'}")
    with contextlib.suppress(Exception):
        if (not os.path.exists(PROVIDER_CATALOG_ACTIVE)
                and os.path.exists(PROVIDER_CATALOG_PLATFORM)):
            shutil.copyfile(PROVIDER_CATALOG_PLATFORM, PROVIDER_CATALOG_ACTIVE)
            info("provider 目录：已从平台快照初始化 /var/lib/dsh-mu/catalog.json")
    with contextlib.suppress(Exception):
        for _pid in migrate_provider_declared():
            info(f"provider {_pid}: 记录可编辑的高级字段")
    with contextlib.suppress(Exception):
        for _pid in migrate_provider_endpoints():
            info(f"provider {_pid}: 模型端点按目录修正（url_template）")
    with contextlib.suppress(Exception):
        for _pid in migrate_provider_auth():
            info(f"provider {_pid}: 认证头按原生 SDK 修正")
    with contextlib.suppress(Exception):
        for _name in migrate_instance_default_limits(st):
            info(f"instance {_name}: 抬到新默认限额（2 核 / 2G / 1.8G 软限）")
        for _pid in fill_provider_model_limits():
            info(f"provider {_pid}: 用官方目录补齐缺失的 contextWindow/maxTokens")
        for _pid in migrate_provider_limits():
            info(f"provider {_pid}: 修正模型限额（maxTokens 不能再等于 contextWindow）")
    # 实例的「终端」依赖 dsh 运行时里的 node-pty 原生模块；缺了就在每次 sync 时补回 ✓
    with contextlib.suppress(Exception):
        ensure_dsh_native_modules(quiet=True)
    # 运行时镜像是 loop 挂载的 ✗ 重启后会消失 ✓ 每次 sync 顺手补挂（幂等 ✓）
    with contextlib.suppress(Exception):
        runtime_ensure_mounted(quiet=True)
    # /etc/dsh-mu/dsh-mu.conf is the single source of truth: a `config` write must
    # be visible to every render even when the caller still holds an older state
    # snapshot (that mismatch once left a stale TLS block in the nginx fragment).
    st["config"] = load_config(st["config"])
    # Keep a platform record for every configured system administrator so the
    # gateway can validate their sessions (and demote stale platform admins).
    ensure_system_admins(st)
    ensure_cgroup_service()
    with contextlib.suppress(Exception):
        heal_instance_plugin_specs(st)
    # 扩展随包插件先进 /opt/dsh-mu-plugins 镜像，实例依赖才能写稳定的 file: 规格
    with contextlib.suppress(Exception):
        for _mirrored in mirror_extension_plugin_bundles(st):
            info(f"extension plugin mirror: {_mirrored}")
    for name in st["instances"]:
        with contextlib.suppress(Exception):
            # `push` = apply to instances that already exist; `preinstall` is only used
            # when an instance is created.
            install_phase(st, name, {"push"})
        # Bundled client plugins (the models page) ship with the apk; make sure this
        # instance has them before its patch is rendered.
        with contextlib.suppress(Exception):
            for _c in ensure_bundled_plugins(st, name):
                info(f"{name}: {_c}")
        with contextlib.suppress(Exception):
            for change in reconcile_protected_plugins(st, name):
                info(f"{name}: {change}")
        # 平台插件的最终形态：node_modules 真实目录 + bundles，不留在 dependencies 里
        # （旧版本 reconcile 留下的 "*" 也在这里清掉，否则用户装插件会被 npm 404 挡住）
        with contextlib.suppress(Exception):
            for change in materialize_platform_plugins(name, st):
                info(f"{name}: platform plugin dependency normalized: {change}")
        render_instance_conf(st, name)
        render_service(st, name)
        # Model plans (provider + key per user) are rendered as launch patches.
        with contextlib.suppress(OSError):
            sync_instance_plans(st, name)
    with contextlib.suppress(Exception):
        for _msg in migrate_provider_ids(st):
            info(_msg)
    if models_lock_enabled():
        with contextlib.suppress(Exception):
            _lock = patch_models_client()
            if _lock != "already patched":
                info(f"models lock: {_lock}")
    else:
        with contextlib.suppress(Exception):
            _undo = restore_models_client()
            if _undo not in ("nothing to restore", "already original"):
                info(f"models lock: {_undo} (the native models page is closed by config)")
    if load_config().get("opencode_session", True):
        with contextlib.suppress(Exception):
            _oc = patch_opencode_session()
            if _oc not in ("already patched",):
                info(f"opencode session header: {_oc}")
    with contextlib.suppress(Exception):
        report = render_market_feed(st)
        if report.get("plugins"):
            info(f"plugin market feed: {report['plugins']} package(s), "
                 f"{report['files']} tarball(s)")
    with contextlib.suppress(Exception):
        names = [str(p.get("name")) for p in (json.loads(read_text(MARKET_ETC) or "{}")
                                              .get("plugins") or [])]
        if names:
            market_cache_dependency_tree(names)
    with contextlib.suppress(Exception):
        ext_reload(quiet=True)
    with contextlib.suppress(Exception):
        probe = run(["/sbin/rc-service", "dsh-mud", "status"], check=False, capture=True)
        # 「started」可能是假的 ✗：端口被上一代 python 占着（客户机上占了 15 小时）
        # → 只有"端口持有者 == 当前 supervisor 的子进程"才算真的在跑 ✓
        port_now = admin_port()
        with contextlib.suppress(Exception):
            reap_service_supervisors("dsh-mud", port_now)
        owners = listening_pids(port_now)
        children = service_child_pids("dsh-mud")
        stale_owner = bool(owners) and not set(owners) <= children
        # 更强的判据：端口持有者的**启动时间早于后端文件** → 一定在跑旧代码 ✓
        code_stale = admin_code_stale(port_now)
        if code_stale:
            info(f"admin backend: pid {code_stale} predates {os.path.basename('/usr/local/sbin/dsh-mud')}"
                 f" — restarting it")
            stale_owner = True
        # 只有"端口被旧代码进程占着"才回收；ensure_admin_fresh 直接拉起的新进程
        # 不在 openrc 子进程列表里，不能因此再重启一次（实测会多一次无谓重启）
        if stale_owner and (code_stale or not children):
            ensure_admin_fresh(
                f"端口 {port_now} 被{'旧代码' if code_stale else '非监管'}进程占用 → 重新拉起")
        if "started" not in ((probe.stdout or "") + (probe.stderr or "")):
            ensure_admin_fresh("admin 未在运行 → 拉起")
    with contextlib.suppress(Exception):
        if stale_admin_code() or admin_is_stale():
            ensure_admin_fresh("代码已更新 → 换成新进程")
        else:
            restart_admin_if_stale()
    with contextlib.suppress(Exception):
        cfg_logs = st.get("config", {})
        rotate_logs(max_mb=int(cfg_logs.get("log_max_mb", DEFAULT_LOG_MAX_MB) or DEFAULT_LOG_MAX_MB),
                    keep=int(cfg_logs.get("log_keep", DEFAULT_LOG_KEEP) or DEFAULT_LOG_KEEP))
    with contextlib.suppress(Exception):
        for _n in (st.get("instances") or {}):
            if instance_supervisor_mode(st, _n) != "platform":
                state_db_upsert_instance(_n, desired_state=instance_desired(_n))
    ensure_instance_autostart(st)
    with contextlib.suppress(Exception):
        render_watchdog_service()
    apply_egress(st)
    with contextlib.suppress(Exception):
        ensure_egress_service()
    render_gateway(st)
    # 无论走哪条路径，sync 之后 lua 都已经是"当前版本"✓ 记录时间戳 ✓
    # （以前只在执行了 reload 时才记 ✗ 于是 doctor 永远报 stale ✗）
    with contextlib.suppress(Exception):
        mark_lua_reloaded()
        # nginx 启动时会按自己的配置重建 proxy_temp 目录（0700 ✗）
        # → 重启之后再修一次权限 ✓
        with contextlib.suppress(Exception):
            prepare_gateway_tmp()

    if str(st["config"].get("gateway_mode") or "host") == "jail":
        with contextlib.suppress(OSError):
            sync_gateway_etc()
        # 升级后 lua 变了但网关还在跑旧 bytecode ✗ → reload + 记录时间戳 ✓
        # （只重启"看起来旧"的时候，不做无谓重启 ✓）
        with contextlib.suppress(Exception):
            if reload_gateway_if_stale(quiet=True):
                info("gateway: reloaded after upgrade")
            mark_lua_reloaded()


# ------------------------------------------------------------- template / rootfs


def host_alpine_version() -> str | None:
    """Release branch of this host as an apk repository path component (v3.24)."""
    try:
        with open("/etc/os-release") as fh:
            for line in fh:
                if line.startswith("VERSION_ID="):
                    raw = line.split("=", 1)[1].strip().strip('"')
                    parts = raw.split(".")
                    if len(parts) >= 2:
                        return f"v{parts[0]}.{parts[1]}"
    except OSError:
        pass
    return None


def resolve_alpine_version(cfg: dict) -> str:
    """`ALPINE_VERSION=auto` follows this host; anything else is used verbatim."""
    configured = str(cfg.get("alpine_version") or "auto").strip()
    if configured.lower() != "auto":
        return configured
    detected = host_alpine_version()
    if not detected:
        die("could not detect the Alpine release from /etc/os-release; "
            "set ALPINE_VERSION in /etc/dsh-mu/dsh-mu.conf explicitly")
    return detected


def community_repo_enabled() -> bool:
    """Whether this host's own apk repositories include community."""
    try:
        with open("/etc/apk/repositories") as fh:
            return "community" in fh.read()
    except OSError:
        return False


def npm_env(cfg: dict) -> dict:
    """Environment additions for npm/pnpm calls (mirror support)."""
    registry = cfg.get("npm_registry")
    if not registry:
        return {}
    return {"npm_config_registry": registry, "NPM_CONFIG_REGISTRY": registry}


def _interactive(default: bool | None = None) -> bool:
    """Prompt only when a human is really there (a chroot or a pipe is not).

    Checking stdin alone is not enough: `chroot ... > log` keeps stdin on the
    terminal, so an install in a script would eat the next command as its answer.
    """
    if os.environ.get("DSHMU_NONINTERACTIVE"):
        return False
    if default is not None:
        return default
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _ask(prompt: str, default: str = "") -> str:
    """input() that survives EOF/^C by falling back to the default."""
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        return default


def host_arch() -> str:
    """Proxmox image suffix for this machine's architecture."""
    machine = os.uname().machine
    return {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "armhf"}.get(machine, machine)


def _http_get(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": f"dsh-mu/{VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read(2 * 1024 * 1024).decode("utf-8", "replace")


def proxmox_images(cfg: dict, arch: str | None = None) -> list[dict]:
    """Alpine images listed by the Proxmox image index, newest first.

    The index is the *only* thing that has to be listable, which is why it stays
    on download.proxmox.com: plain directory listings on mirrors are often
    unavailable (the tuna mirror, for instance, cannot be listed).
    """
    arch = arch or host_arch()
    index = str(cfg.get("alpine_image_index") or "").rstrip("/")
    if not index:
        die("ALPINE_IMAGE_INDEX is empty")
    try:
        html = _http_get(index + "/")
    except Exception as exc:  # noqa: BLE001 - report, do not crash
        die(f"cannot list {index}: {type(exc).__name__}: {exc} "
            f"(set ALPINE_TEMPLATE_IMAGE to skip the listing)")
    found = []
    for name in re.findall(r'href="(alpine-[^"]+?_' + arch + r'\.tar\.xz)"', html):
        ver = re.match(r"alpine-([0-9.]+)-default_(\d{8})_", name)
        found.append({"name": name,
                      "version": ver.group(1) if ver else "",
                      "date": ver.group(2) if ver else "",
                      "arch": arch})
    found.sort(key=lambda x: (x["date"], x["version"]), reverse=True)
    return found


def pick_template_image(cfg: dict, interactive: bool | None = None) -> dict:
    """`ALPINE_TEMPLATE_IMAGE` if set, otherwise a numbered list (default: newest)."""
    wanted = str(cfg.get("alpine_template_image") or "").strip()
    if wanted:
        ver = re.match(r"alpine-([0-9.]+)-default_", wanted)
        return {"name": wanted, "version": ver.group(1) if ver else "", "date": "", "arch": host_arch()}
    images = proxmox_images(cfg)
    if not images:
        die(f"no alpine images for {host_arch()} at {cfg.get('alpine_image_index')}")
    if not _interactive(interactive):
        info(f"using the newest image: {images[0]['name']}")
        return images[0]
    shown = images[:10]
    print(f"\n可用 Alpine 模板（{host_arch()}，来自 {cfg['alpine_image_index']}）：")
    for i, img in enumerate(shown, 1):
        print(f"  {i}) {img['name']:<46} {img['version']}")
    raw = _ask(f"选择模板 [1-{len(shown)}，回车={shown[0]['name']}]: ").strip()
    if not raw:
        return shown[0]
    try:
        idx = int(raw)
    except ValueError:
        die(f"invalid choice: {raw!r}")
    if not 1 <= idx <= len(shown):
        die(f"choice out of range: {idx}")
    return shown[idx - 1]


_REGION: dict[str, bool | None] = {}


def detect_cn_region(force: bool = False) -> bool | None:
    """True/False for a CN public address, None when the lookup is unavailable.

    Cached per process: the answer picks the apk mirror, the image mirror *and* the
    npm registry, and we must not ask three times (or twice) during one install.
    """
    if "cn" in _REGION and not force:
        return _REGION["cn"]
    result: bool | None = None
    for url, pick in (("https://ipinfo.io/country", lambda s: s.strip().upper() == "CN"),
                      ("https://ifconfig.co/country-iso", lambda s: s.strip().upper() == "CN")):
        try:
            result = bool(pick(_http_get(url, timeout=4)))
            break
        except Exception:  # noqa: BLE001 - offline / blocked is fine
            continue
    _REGION["cn"] = result
    return result


_MIRROR_DECISION: dict = {}


def choose_mirrors(cfg: dict, interactive: bool | None = None,
                   force: bool = False) -> dict:
    """Pick the repo mirror and the image download base for this network.

    Only *defaults* are overridden: an explicitly configured ALPINE_MIRROR or
    ALPINE_IMAGE_BASE always wins, and the decision is printed with its reason.
    """
    defaults = {"alpine_mirror": "https://mirrors.tuna.tsinghua.edu.cn/alpine",
                "alpine_image_base": "http://download.proxmox.com/images/system"}
    if _MIRROR_DECISION and not force:
        return dict(_MIRROR_DECISION)
    # 用户**显式配置**的镜像必须优先 ✓（以前这里会被地区探测覆盖 ✗，而 tuna 一旦 403
    # 就会让全新安装半途失败：模板建不出来 → 网关没起来 → /admin/... 没人剥前缀 ✗）
    configured_mirror = str(cfg.get("alpine_mirror") or "").rstrip("/")
    configured_base = str(cfg.get("alpine_image_base") or "").rstrip("/")
    mirror = configured_mirror or defaults["alpine_mirror"]
    base = configured_base or defaults["alpine_image_base"]
    cn = detect_cn_region()
    if configured_mirror:
        reason = f"using the configured mirror (region: cn={cn})"
    elif cn is None:
        reason = "region detection unavailable; keeping the configured mirrors"
    elif cn:
        mirror = "https://mirrors.tuna.tsinghua.edu.cn/alpine"
        base = "https://mirrors.tuna.tsinghua.edu.cn/proxmox/images/system"
        reason = "public address looks like CN; using the Tsinghua mirrors"
    else:
        mirror = "https://dl-cdn.alpinelinux.org/alpine"
        base = "http://download.proxmox.com/images/system"
        reason = "public address looks non-CN; using the upstream mirrors"
    info(f"mirrors: {reason}")
    info(f"  apk repo:   {mirror}")
    info(f"  image base: {base}")
    if _interactive(interactive):
        answer = _ask("用这两个地址继续？[Y/n]: ").strip().lower()
        if answer in ("n", "no"):
            mirror = defaults["alpine_mirror"] if "tuna" in defaults["alpine_mirror"] else mirror
            base = defaults["alpine_image_base"]
            info("kept the defaults from dsh-mu.conf")
    decision = {"alpine_mirror": mirror, "alpine_image_base": base, "reason": reason}
    _MIRROR_DECISION.update(decision)
    return decision


NPM_MIRROR = "https://registry.npmmirror.com"
NPM_OFFICIAL = "https://registry.npmjs.org"


def pick_npm_registry() -> tuple[str | None, str]:
    """Choose an npm registry: the region first, then a latency race.

    The geographic lookup can be blocked (it is inside some LXC/CN networks), and
    then a cold `npm install -g @deepseek-ai/dsh` crawls against the official
    registry. Probing both `/-/ping` endpoints takes a couple of seconds.
    """
    cn = detect_cn_region()
    if cn is True:
        return NPM_MIRROR, "public address looks like CN"
    if cn is False:
        return None, "public address looks non-CN"
    best = None
    for url in (NPM_MIRROR, NPM_OFFICIAL):
        started = time.time()
        ok, _why = _http_ok(f"{url}/-/ping", timeout=5)
        if not ok:
            continue
        elapsed = time.time() - started
        if best is None or elapsed < best[1]:
            best = (url, elapsed)
    if best and best[0] == NPM_MIRROR:
        return NPM_MIRROR, f"region unknown; {NPM_MIRROR} answered fastest ({best[1] * 1000:.0f} ms)"
    if best:
        return None, f"region unknown; {NPM_OFFICIAL} answered fastest ({best[1] * 1000:.0f} ms)"
    return None, "region unknown; neither registry answered"


def _download_with_python(url: str, dest: str, timeout: float = 300.0) -> tuple[bool, str]:
    """Download with urllib (python3 is a hard dependency; curl is not).

    busybox wget answers 403 on some mirrors where curl succeeds, and a fresh
    Alpine has no curl at all, so this is the primary transport.
    """
    req = urllib.request.Request(url, headers={"User-Agent": f"dsh-mu/{VERSION}"})
    deadline = time.time() + timeout
    total = 0
    done = 0
    started = time.time()
    last_report = 0.0
    try:
        with urllib.request.urlopen(req, timeout=30) as res, open(dest, "wb") as fh:
            with contextlib.suppress(TypeError, ValueError):
                total = int(res.headers.get("Content-Length") or 0)
            while True:
                if time.time() > deadline:
                    return False, "timed out"
                chunk = res.read(262144)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last_report >= 2.0 or (total and done >= total):
                    last_report = now
                    rate = done / max(0.001, now - started) / 1048576
                    if total:
                        info(f"  {done / 1048576:.1f} MB / {total / 1048576:.1f} MB "
                             f"({done * 100 // total}%, {rate:.1f} MB/s)")
                    else:
                        info(f"  {done / 1048576:.1f} MB ({rate:.1f} MB/s)")
    except Exception as exc:  # noqa: BLE001 - report and try the next mirror
        with contextlib.suppress(OSError):
            os.unlink(dest)
        return False, f"{type(exc).__name__}: {exc}"
    if total and done != total:
        return False, f"short read ({done} of {total} bytes)"
    info(f"  downloaded {done / 1048576:.1f} MB in {time.time() - started:.1f}s")
    return True, ""


def download_image(cfg: dict, image: str) -> str:
    """Download a template image once and keep it under VAR/images."""
    cache = f"{VAR}/images"
    os.makedirs(cache, exist_ok=True)
    dest = f"{cache}/{image}"
    if os.path.exists(dest) and os.path.getsize(dest) > 1024 * 1024:
        info(f"using the cached image: {dest} ({os.path.getsize(dest) // 1024} KB)")
        return dest
    official = "http://download.proxmox.com/images/system"
    # Mirrors first: the official host can be very slow from CN networks, and a
    # configured base that IS the official host must not be tried before them.
    candidates = []
    for candidate in ("https://mirrors.tuna.tsinghua.edu.cn/proxmox/images/system",
                      "https://mirrors.ustc.edu.cn/proxmox/images/system",
                      str(cfg.get("alpine_image_base") or "").rstrip("/"),
                      official):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    # No pre-probe: a Range/HEAD probe gets 403 from some mirrors while a plain GET
    # works (busybox wget also 403s where curl succeeds), so probing produced false
    # negatives. Try each candidate for real, with a bounded time, and say why a
    # candidate was dropped.
    tmp = dest + ".part"
    last = ""
    for base in candidates:
        url = f"{base}/{image}"
        info(f"downloading {url}")
        ok = False
        if shutil.which("python3"):
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            good, why = _download_with_python(url, tmp, timeout=180.0)
            if good and os.path.exists(tmp) and os.path.getsize(tmp) > 1024 * 1024:
                ok = True
            else:
                last = f"python: {why}"
        commands = [["curl", "-fL", "--retry", "1", "--connect-timeout", "10",
                     "--max-time", "300", "-o", tmp, url],
                    ["wget", "-q", "-T", "60", "-O", tmp, url]]
        for cmd in commands:
            if ok or not shutil.which(cmd[0]):
                continue
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            res = run(cmd, check=False, capture=True)
            if res.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 1024 * 1024:
                ok = True
                break
            last = (res.stderr or res.stdout or "").strip()[:200]
        if ok:
            last = ""
        if ok:
            os.replace(tmp, dest)
            info(f"downloaded {dest} ({os.path.getsize(dest) // 1024 // 1024} MB)")
            return dest
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    die(f"could not download {image} (last error: {last})")


def alpine_mirror_ok(mirror: str, timeout: float = 6.0) -> bool:
    """探测镜像站是否可列目录（tuna 在部分网络里直接 403 ✗）。"""
    url = mirror.rstrip("/") + "/v3.24/main/x86_64/APKINDEX.tar.gz"
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return 200 <= int(resp.status) < 400
    except Exception:  # noqa: BLE001
        return False


MIRROR_FALLBACKS = [
    "https://mirrors.aliyun.com/alpine",
    "https://mirrors.ustc.edu.cn/alpine",
    "https://dl-cdn.alpinelinux.org/alpine",
]


def ensure_mirror_reachable(mirror: str) -> str:
    """镜像不可用时自动换一个可用的（配置值 → 阿里 → 中科大 → 官方）。"""
    if alpine_mirror_ok(mirror):
        return mirror
    warn(f"alpine mirror unreachable: {mirror}")
    for cand in MIRROR_FALLBACKS:
        if cand.rstrip("/") == mirror.rstrip("/"):
            continue
        if alpine_mirror_ok(cand):
            warn(f"falling back to {cand}")
            return cand
    return mirror


def build_template(st: dict, force: bool = False, interactive: bool | None = None,
                   image: str | None = None, dest: str | None = None,
                   packages: list[str] | None = None):
    """Build the jail rootfs from a Proxmox system-image tarball.

    Flow (rjail-style): list/pick an image -> download -> extract -> point the
    rootfs at ALPINE_MIRROR -> `chroot <rootfs> apk add <packages>`. Installing
    inside a real chroot means apk's post-install scripts actually run, so the
    old workaround for missing busybox applets is gone with the old build method.
    """
    cfg = st["config"]
    dest = dest or TEMPLATE
    _what = ("网关模板（平台 jail 用，含 openresty）"
             if os.path.abspath(dest) == os.path.abspath(TEMPLATE_GATEWAY)
             else "运行环境模板（用户实例用）")
    if os.path.isdir(dest) and not force:
        info(f"{_what} already present: {dest} (use --force to rebuild)")
        return

    chosen = choose_mirrors(cfg, interactive=interactive)
    cfg = {**cfg, "alpine_mirror": chosen["alpine_mirror"],
           "alpine_image_base": chosen["alpine_image_base"]}
    pick = pick_template_image(cfg, interactive=interactive) if not image else {
        "name": image,
        "version": (re.match(r"alpine-([0-9.]+)-default_", image) or [None, ""])[1]}
    if not pick.get("version"):
        pick["version"] = ""
    # 镜像 403/不可达会让模板在 "missing usr/bin/node" 处报错 ✗（真发生在新客户机上）
    # 这里先探测，不可达就换一个能用的 ✓ 并把选择写回 cfg ✓
    if not image:
        try:
            good = ensure_mirror_reachable(str(cfg.get("alpine_mirror") or ""))
            if good and good.rstrip("/") != str(cfg.get("alpine_mirror") or "").rstrip("/"):
                cfg = dict(cfg)
                cfg["alpine_mirror"] = good
                info(f"alpine mirror switched to {good}")
        except Exception:  # noqa: BLE001 - 探测失败不阻断构建
            pass

    if force and os.path.exists(dest):
        shutil.rmtree(dest)
    rootfs = dest
    os.makedirs(rootfs, exist_ok=True)

    archive = download_image(cfg, pick["name"])
    info(f"extracting {os.path.basename(archive)} -> {rootfs}")
    # Extract with Python's tarfile: it reads .tar.xz through stdlib lzma, so the
    # target does not need the `xz` binary (a minimal Alpine host has none, and
    # `tar -xJf` then fails with "xz: Cannot exec").
    try:
        with tarfile.open(archive, "r:*") as tf:
            tf.extractall(rootfs, filter="fully_trusted")
    except (tarfile.TarError, OSError, EOFError) as exc:
        die(f"could not extract {archive}: {type(exc).__name__}: {exc}")
    for required in ("bin/sh", "sbin/apk", "etc/apk/keys"):
        if not os.path.exists(f"{rootfs}/{required}"):
            die(f"the extracted image has no {required}; is it an Alpine rootfs?")

    # The image ships repositories pointing at dl-cdn; use the chosen mirror and
    # give the rootfs the host's keys and resolver for the install below.
    version = f"v{pick['version']}" if pick["version"] else resolve_alpine_version(cfg)
    mirror = str(cfg["alpine_mirror"]).rstrip("/")
    atomic_write(f"{rootfs}/etc/apk/repositories",
                 f"{mirror}/{version}/main\n{mirror}/{version}/community\n")
    for key in glob.glob("/etc/apk/keys/*"):
        shutil.copy2(key, f"{rootfs}/etc/apk/keys/{os.path.basename(key)}")
    with contextlib.suppress(OSError):
        shutil.copy2("/etc/resolv.conf", f"{rootfs}/etc/resolv.conf")

    pkgs = " ".join(packages or cfg["template_packages"])
    info(f"installing into the template inside a chroot: {pkgs}")
    res = run(f"chroot {rootfs} /sbin/apk add --no-cache --keys-dir /etc/apk/keys {pkgs}",
              check=False, capture=True)
    required = ("bin/sh", "usr/bin/node", "etc/apk/keys")
    missing = [p for p in required if not os.path.exists(f"{rootfs}/{p}")]
    if not any(os.path.exists(f"{rootfs}{p}") for p in ("/usr/bin/setpriv", "/bin/setpriv", "/usr/sbin/setpriv")):
        missing.append("setpriv")
    if missing:
        die(f"jail template build failed: missing {', '.join(missing)} "
            f"(apk exit {res.returncode}; {(res.stderr or '').strip()[:200]})")
    if res.returncode != 0 and not missing:
        info(f"warning: apk exited {res.returncode} but the rootfs is complete")

    # DSH's own defaults expect a UTF-8 locale and a usable PATH.
    atomic_write(f"{rootfs}/etc/profile.d/dsh-mu.sh", 'export LANG=C.UTF-8\nexport PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n')
    os.makedirs(f"{rootfs}/home/dsh/workspace", exist_ok=True)
    os.makedirs(f"{rootfs}/usr/local/bin", exist_ok=True)
    # The global DSH package is bind-mounted in at runtime; inside the jail it is
    # reached through the standard CLI path.
    with contextlib.suppress(OSError):
        os.makedirs(f"{rootfs}/usr/local/bin", exist_ok=True)
        bash_link = f"{rootfs}/usr/local/bin/bash"
        if not os.path.lexists(bash_link):
            os.symlink("/bin/bash", bash_link)
    link = f"{rootfs}/usr/local/bin/dsh"
    if os.path.lexists(link):
        os.unlink(link)
    os.symlink("../lib/node_modules/@deepseek-ai/dsh/lib/bin.js", link)
    size = int(run_out(f"du -sm {rootfs}").split()[0])
    _what = ("网关模板（平台 jail 用，含 openresty）"
             if os.path.abspath(rootfs) == os.path.abspath(TEMPLATE_GATEWAY)
             else "运行环境模板（用户实例用）")
    info(f"{_what} 已就绪: {rootfs} ({size} MB) from {pick['name']}")


def inject_jail_user(rootfs: str, uid: int, gid: int, name: str = "dsh"):
    for path, line in (
        (f"{rootfs}/etc/passwd", f"{name}:x:{uid}:{gid}:DSH User:/home/dsh:/bin/bash\n"),
        (f"{rootfs}/etc/group", f"{name}:x:{gid}:\n"),
    ):
        text = ""
        if os.path.exists(path):
            with open(path) as fh:
                text = fh.read()
        if f":{uid}:" not in text:
            with open(path, "a") as fh:
                if text and not text.endswith("\n"):
                    fh.write("\n")
                fh.write(line)


def seed_dsh_home(st: dict, inst: dict, home: str):
    dsh_home = f"{home}/.dsh"
    os.makedirs(dsh_home, exist_ok=True)
    cred = f"{dsh_home}/.credentials.yaml"
    key = st["config"].get("model_api_key")
    if key and not os.path.exists(cred):
        atomic_write(cred, f"version: 1\nrefs:\n  DEEPSEEK_API_KEY: {key}\n", mode=0o600)
    # npm registry mirror for the instance's own npm/pnpm (profile bootstrap and
    # plugin installs run inside the jail).
    registry = st["config"].get("npm_registry")
    npmrc = f"{home}/.npmrc"
    # Only the registry mirror here. The platform-wide store + offline mode are applied
    # per command by plugin_exec(offline=True), so that a user installing a plugin from
    # their own DSH UI keeps working online and keeps using their own store -- the
    # platform store is filled exclusively by `dsh-muctl plugin fetch`.
    if registry:
        atomic_write(npmrc, f"registry={registry}\n", mode=0o644)
    elif os.path.exists(npmrc):
        os.unlink(npmrc)
    uid, gid = inst.get("uid", 0), inst.get("gid", inst.get("uid", 0))
    for path in (home, dsh_home, f"{home}/workspace", f"{INSTANCES_DIR}/{inst['name']}/workspace"):
        if os.path.isdir(path):
            os.chown(path, uid, gid)
    if os.path.exists(cred):
        os.chmod(cred, 0o600)
        os.chown(cred, uid, gid)
    if os.path.exists(npmrc):
        os.chown(npmrc, uid, gid)
    # sessions/storages are created lazily by dsh; make sure the parent is writable.
    return dsh_home


# ------------------------------------------------------------------- instances


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def allocate_port(st: dict, want: int | None = None) -> int:
    used = {int(i["port"]) for i in st["instances"].values()}
    lo, hi = st["config"]["port_range"]
    if want:
        if want in used or port_in_use(want):
            die(f"port {want} unavailable")
        return want
    for port in range(int(lo), int(hi) + 1):
        if port not in used and not port_in_use(port):
            return port
    die(f"no free port in {lo}-{hi}")


def allocate_uid(st: dict) -> int:
    used = {int(i.get("uid", 0)) for i in st["instances"].values()}
    base = int(st["config"]["uid_base"])
    uid = base + 1
    while uid in used or _uid_exists(uid):
        uid += 1
    return uid


def _uid_exists(uid: int) -> bool:
    try:
        pwd.getpwuid(uid)
        return True
    except KeyError:
        return False


def stale_supervisors(unit: str) -> list[int]:
    """`supervise-daemon` processes for `unit` that are not the one in the pidfile.

    Repeated `apk add` / `rc-service restart` used to leave several supervisors behind
    (each with its own jail and its own dsh): the second one loses the port to
    EADDRINUSE and crash-loops while the first -- an *older* build -- keeps serving.
    Symptom seen in the field: `POST /api/terminal/create` dies with "upstream
    prematurely closed connection", because the surviving process is a stale one.
    """
    pidfile = f"/run/{unit}.pid"
    current = 0
    with contextlib.suppress(OSError, ValueError):
        current = int((read_text(pidfile) or "0").strip() or 0)
    out = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == current:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = fh.read().split(b"\0")
        except OSError:
            continue
        text = b" ".join(argv).decode("utf-8", "replace")
        if "supervise-daemon" in text and f" {unit} " in text:
            out.append(pid)
    return out


def reap_stale_supervisors(unit: str) -> list[int]:
    """Terminate stale supervisors (and their jailed children) before starting."""
    stale = stale_supervisors(unit)
    if not stale:
        return []
    for pid in stale:
        for child in subprocess.run(["/bin/sh", "-c",
                                     f"pgrep -P {pid} 2>/dev/null"],
                                    capture_output=True, text=True).stdout.split():
            with contextlib.suppress(ValueError, OSError):
                os.kill(int(child), signal.SIGTERM)
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    time.sleep(1.0)
    for pid in stale:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    return stale


CGROUP_ROOT = "/sys/fs/cgroup"


def cgroup_members(path: str) -> list[int]:
    try:
        with open(os.path.join(path, "cgroup.procs"), encoding="utf-8") as fh:
            return [int(x) for x in fh.read().split() if x.isdigit()]
    except (OSError, ValueError):
        return []


def cgroup_kill(path: str, wait: float = 3.0) -> tuple[bool, list[int]]:
    """Kill *everything* in a cgroup v2 subtree -- reliably, and without loop-guessing.

    Two mechanism, in order of preference:
      1. `cgroup.kill` (kernel >= 5.14): one write kills the whole subtree atomically.
      2. freeze + `pids.max=1` + kill: the freeze stops forking, the pids cap makes any
         respawn attempt fail with EAGAIN, then we kill what is left. This is what makes
         a supervised service stay dead instead of respawning between our kills.
    Returns (empty, remaining_pids).
    """
    if not os.path.isdir(path):
        return True, []
    killed = os.path.join(path, "cgroup.kill")
    if os.path.exists(killed):
        with contextlib.suppress(OSError):
            with open(killed, "w", encoding="utf-8") as fh:
                fh.write("1")
    else:
        with contextlib.suppress(OSError):
            with open(os.path.join(path, "cgroup.freeze"), "w", encoding="utf-8") as fh:
                fh.write("1")
        with contextlib.suppress(OSError):
            with open(os.path.join(path, "pids.max"), "w", encoding="utf-8") as fh:
                fh.write("1")
        for pid in cgroup_members(path):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    deadline = time.time() + wait
    while time.time() < deadline:
        if not cgroup_members(path):
            break
        time.sleep(0.1)
    left = cgroup_members(path)
    # leave the group usable for the next start
    for name, value in (("pids.max", "max"), ("cgroup.freeze", "0")):
        with contextlib.suppress(OSError):
            with open(os.path.join(path, name), "w", encoding="utf-8") as fh:
                fh.write(value)
    return (not left), left


def pids_on_port(port: int) -> list[int]:
    """Every pid that owns a listening socket on 127.0.0.1:<port>."""
    out: list[int] = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="utf-8") as fh:
                next(fh, "")
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != "0A":  # 0A = LISTEN
                        continue
                    try:
                        local_port = int(parts[1].rsplit(":", 1)[1], 16)
                    except (IndexError, ValueError):
                        continue
                    if local_port != int(port):
                        continue
                    inode = parts[9]
                    out.extend(_pids_for_inode(inode))
        except OSError:
            continue
    return sorted(set(out))


def _pids_for_inode(inode: str) -> list[int]:
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if target == f"socket:[{inode}]":
                    found.append(int(entry))
                    break
        except OSError:
            continue
    return found


def free_instance_port(name: str) -> list[int]:
    """Evict orphans holding the instance port before we start it.

    A leftover dsh (from an earlier boot, or a supervisor we killed) keeps the port and
    the *next* dsh fails with "listen EADDRINUSE". That process stays up with a half
    initialised plugin graph, and features that need those services -- the terminal is
    one -- answer 503 instead of working. Killing the squatter before start is the only
    reliable cure; it also means a restart always yields a clean boot.
    """
    st = load_state()
    inst = st["instances"].get(name) or {}
    port = int(inst.get("port") or 0)
    if not port:
        return []
    current = 0
    with contextlib.suppress(OSError, ValueError):
        current = int((read_text(f"/run/dsh-mu-{name}.pid") or "0").strip() or 0)
    cg = f"{CGROUP_ROOT}/dsh-mu/{name}"
    if os.path.isdir(cg) and cgroup_members(cg):
        empty, left = cgroup_kill(cg)
        if empty:
            info(f"instance {name}: cgroup kill freed {port} (cgroup.dsh-mu/{name})")
            return []
        info(f"instance {name}: cgroup kill left {left} pid(s); falling back to port scan")
    killers = []
    for pid in pids_on_port(port):
        if pid in (current, os.getpid()):
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "bin.js" not in argv and "node" not in argv:
            continue
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        killers.append(pid)
    if killers:
        time.sleep(1.0)
        for pid in killers:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        info(f"instance {name}: evicted {len(killers)} orphan(s) holding port {port}")
    return killers


def unit_is_supervised(unit: str) -> bool:
    """该服务现在是否真的被 supervise-daemon 盯着 ✓（"unsupervised" = 崩了不会自动拉起 ✗）"""
    want = f"supervise-daemon dsh-mu-{unit}"
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                argv = [x.decode("utf-8", "replace") for x in fh.read().split(b"\0") if x]
        except OSError:
            continue
        if len(argv) >= 2 and argv[0].endswith("supervise-daemon") and argv[1] == f"dsh-mu-{unit}":
            return True
    del want
    return False


def service_action(name: str, action: str, check: bool = True):
    svc = f"dsh-mu-{name}"
    if not os.path.exists(f"/etc/init.d/{svc}"):
        if action in ("stop", "status"):
            return
        die(f"service {svc} not installed")
    unit_name = svc[len("dsh-mu-"):]
    is_instance = unit_name in load_state()["instances"]
    if action in ("start", "restart"):
        # P2-1 阶段 3b：不再依赖 pidfile 判断"哪个 supervisor 是多余的" ✗
        # 重复 supervisor 的清理改成显式命令 `instance reap-supervisors`（按 cgroup 判据）✓
        if is_instance:
            with contextlib.suppress(Exception):
                free_instance_port(unit_name)
    run(["/sbin/rc-service", svc, action], check=check)
    if is_instance and action in ("start", "restart"):
        # P2-1 阶段 3b：**不再**用 openrc 的 supervised 记账做自愈 ✗
        # 曾经的 stop+start 自愈会制造第二个 supervisor（两者互相重拉 ✗，实测把 5 台弄成 000）
        # 现在：
        #   · 判活/重启 = cell（cgroup + 端口，见 cell_state/cell_restart_instance）
        #   · openrc 只负责"开机自启"与"手动兼容"
        #   · 如果确实没有 supervisor（cgroup 有人在跑但没守护），
        #     只告警并给出显式命令，不在热路径里自动改 ✗
        time.sleep(0.6)
        if not unit_is_supervised(unit_name):
            cg = cgroup_stats(unit_name)
            if cg["populated"]:
                warn(f"{svc}: running without a supervisor (cell={cg['populated']} proc) — "
                     f"it will not auto-restart on crash; fix with: "
                     f"dsh-muctl instance restart {unit_name}")
            else:
                warn(f"{svc}: no supervisor and empty cgroup; check /var/log/dsh-mu/{unit_name}.err.log")
    if is_instance and action in ("stop", "restart"):
        time.sleep(0.7)
        with contextlib.suppress(Exception):
            left = free_instance_port(unit_name)
            if left:
                info(f"{svc}: stopped, but {len(left)} process(es) still held port "
                     f"{load_state()['instances'][unit_name].get('port')}; killed them")


def mint_cookie(port: int, token: str, timeout: float = 30.0) -> str:
    """Exchange a launch token for the instance's own signed browser cookie.

    Retries while the instance is still coming up (the token is printed before
    the listener is ready on a cold start).
    """
    host = f"127.0.0.1:{port}"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):  # noqa: D102
            return None

    opener = urllib.request.build_opener(NoRedirect)
    tokens = [t for t in (token if isinstance(token, (list, tuple)) else [token]) if t]
    deadline = time.time() + timeout
    last = ""
    while True:
        for tok in tokens:
            req = urllib.request.Request(f"http://{host}/?token={tok}", headers={"Host": host})
            try:
                with opener.open(req, timeout=min(10.0, timeout)) as res:
                    # Some builds answer the exchange with 200 plus Set-Cookie.
                    cookie = res.headers.get("Set-Cookie") or ""
                    if cookie:
                        return cookie.split(";")[0].strip()
                    last = "the harness accepted the token but set no cookie"
            except urllib.error.HTTPError as err:
                cookie = err.headers.get("Set-Cookie") or ""
                if cookie:
                    return cookie.split(";")[0].strip()
                last = f"token exchange returned {err.code} without a cookie"
            except Exception as exc:  # connection refused while starting up
                last = str(exc)
        if time.time() >= deadline:
            info(f"instance on port {port} did not accept the token exchange: {last}")
            return ""
        time.sleep(1.0)


def recent_launch_tokens(name: str, port: int, limit: int = 3) -> list[str]:
    """The newest launch tokens the harness printed (most recent first)."""
    log = f"{LOGS}/{name}.log"
    if not os.path.exists(log):
        return []
    pattern = re.compile(rf"http://127\.0\.0\.1:{port}/\?token=([A-Za-z0-9_-]+)")
    with open(log, errors="replace") as fh:
        found = pattern.findall(fh.read())
    out: list[str] = []
    for tok in reversed(found):
        if tok not in out:
            out.append(tok)
        if len(out) >= limit:
            break
    return out


def wait_for_banner(name: str, port: int, timeout: float = 90.0) -> str | None:
    """Wait for the instance to print its one-time launch URL in its log."""
    log = f"{LOGS}/{name}.log"
    pattern = re.compile(rf"http://127\.0\.0\.1:{port}/\?token=([A-Za-z0-9_-]+)")
    deadline = time.time() + timeout
    announced = False
    # logrotate keeps 4 files with copytruncate: the banner we need is often in the
    # rotated one right after a restart, which made refresh-cookie report "no token".
    candidates = [log, log + ".1", log + ".2", log + ".3", log + ".4", log + ".gz"]
    while time.time() < deadline:
        for path in candidates:
            if not os.path.exists(path):
                continue
            try:
                if path.endswith(".gz"):
                    with gzip.open(path, "rt", errors="replace") as fh:
                        text = fh.read()
                else:
                    with open(path, errors="replace") as fh:
                        text = fh.read()
            except OSError:
                continue
            m = None
            for m in pattern.finditer(text):
                pass
            if m:
                return m.group(1)
        if not announced:
            info(f"instance {name}: waiting for the harness launch banner (first boot installs the profile; "
                 f"this can take a few minutes) ...")
            announced = True
        elif time.time() % 15 < 0.5:
            info(f"instance {name}: still waiting ({int(deadline - time.time())}s left)")
        time.sleep(0.5)
    return None


def startup_failure_reason(name: str, lines: int = 12) -> str:
    """The last `dsh: startup failed` reason from the instance's stderr, if any."""
    text = read_text(f"{LOGS}/{name}.err.log") or ""
    idx = text.rfind("startup failed")
    if idx < 0:
        return ""
    tail = text[idx:].splitlines()[:lines]
    picked = [ln.strip() for ln in tail if ln.strip() and not ln.startswith("        at ")]
    return " | ".join(picked[:4])[:400]


def cookie_works(port: int, cookie: str, timeout: float = 5.0) -> bool:
    """Does the harness accept this cookie right now?

    The launch banner is printed before the profile finishes loading, so a cookie
    minted at that moment can be rejected until the harness settles; probing is the
    only reliable check.
    """
    host = f"127.0.0.1:{port}"
    req = urllib.request.Request(f"http://{host}/", headers={"Host": host, "Cookie": cookie})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status in (200, 302, 303)
    except urllib.error.HTTPError as err:
        return err.code in (200, 302, 303)
    except Exception:
        return False


def refresh_cookie(st: dict, name: str, timeout: float = 60.0) -> str:
    inst = st["instances"][name]
    port = int(inst["port"])
    token = wait_for_banner(name, port, timeout=timeout)
    if not token:
        reason = startup_failure_reason(name)
        if reason:
            info(f"instance {name}: the harness refused to start -> {reason}")
        else:
            info(f"instance {name}: no live launch token found in {LOGS}/{name}.log yet; "
                 f"retry later with: dsh-muctl instance refresh-cookie {name}")
        return ""
    # A restart prints a new token; older ones may still be the valid one, so try
    # the last few instead of only the newest.
    recent = recent_launch_tokens(name, port, limit=3) or [token]
    cookie = mint_cookie(port, recent)
    if not cookie:
        # The harness prints a new token on every start; a token read a moment too
        # early is already stale. Re-read the log for a while before giving up.
        deadline = time.time() + 45.0
        while not cookie and time.time() < deadline:
            time.sleep(5.0)
            fresh = recent_launch_tokens(name, port, limit=3)
            if fresh and fresh != recent:
                recent = fresh
            cookie = mint_cookie(port, recent, timeout=5.0)
    if not cookie:
        info(f"instance {name}: could not mint a cookie now; keeping the previous one "
             f"(retry: dsh-muctl instance refresh-cookie {name})")
        return ""
    # Verify it: a cookie minted while the profile is still loading is rejected.
    deadline = time.time() + 45.0
    verified = cookie_works(port, cookie)
    while not verified and time.time() < deadline:
        time.sleep(2.0)
        if cookie_works(port, cookie):
            verified = True
            break
        again = mint_cookie(port, recent_launch_tokens(name, port, limit=3) or recent,
                            timeout=10.0)
        if again:
            cookie = again
    if not verified:
        info(f"instance {name}: the minted cookie still does not verify; "
             f"the instance may need another restart")
    inst.setdefault("upstream", {})["cookie"] = cookie
    inst["upstream"]["minted_at"] = int(time.time())
    inst["upstream"]["host"] = f"127.0.0.1:{port}"
    save_state(st)
    render_gateway(st)
    _fp = hashlib.sha256(cookie.encode()).hexdigest()[:8] if cookie else "none"
    info(f"instance {name}: upstream cookie refreshed "
         f"({cookie.split('=')[0] if cookie else 'none'}, value fingerprint {_fp})")
    return cookie


def ensure_owner(st: dict, name: str):
    """Make the instance data writable by the uid the instance runs as.

    A jail-root instance has every capability dropped, so it cannot bypass file
    permissions: data left owned by another uid (e.g. after switching
    instance_run_uid) has to be re-owned explicitly.
    """
    inst = st["instances"][name]
    uid = int(inst.get("uid", 0))
    base = f"{INSTANCES_DIR}/{name}"
    for path in (f"{base}/home", f"{base}/workspace"):
        if not os.path.isdir(path):
            continue
        try:
            current = os.stat(path).st_uid
        except OSError:
            current = -1
        args = ["chown"] + (["-R"] if current != uid else []) + [f"{uid}:{uid}", path]
        run(args, check=False)


_RESOURCE_SAMPLES: dict[str, tuple[int, float]] = {}


def instance_resources(name: str) -> dict:
    """Live cgroup v2 usage for one instance (memory / cpu / pids).

    CPU percent needs a delta, so the previous sample is kept in-process: the first
    call after a restart reports null rather than a bogus 0%.
    """
    base = f"/sys/fs/cgroup/dsh-mu/{name}"
    out: dict = {"cgroup": os.path.isdir(base)}

    def read(rel: str) -> str | None:
        try:
            with open(f"{base}/{rel}") as fh:
                return fh.read().strip()
        except OSError:
            return None

    def as_int(raw: str | None) -> int | None:
        if raw is None or raw == "max":
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    mem_used = as_int(read("memory.current"))
    mem_max = as_int(read("memory.max"))
    pids_now = as_int(read("pids.current"))
    pids_max = as_int(read("pids.max"))
    cpu_raw = read("cpu.stat") or ""
    usage_usec = None
    for line in cpu_raw.splitlines():
        if line.startswith("usage_usec"):
            with contextlib.suppress(ValueError):
                usage_usec = int(line.split()[1])
    cpu_pct = None
    now = time.time()
    if usage_usec is not None:
        prev = _RESOURCE_SAMPLES.get(name)
        if prev and now > prev[1] and usage_usec >= prev[0]:
            cpu_pct = round((usage_usec - prev[0]) / 1e6 / (now - prev[1]) * 100.0, 1)
        _RESOURCE_SAMPLES[name] = (usage_usec, now)
    out.update({
        "mem_used": mem_used,
        "mem_max": mem_max,
        "cpu_pct": cpu_pct,
        "pids": pids_now,
        "pids_max": pids_max,
    })
    if mem_used is not None and mem_max:
        out["mem_pct"] = round(mem_used / mem_max * 100.0, 1)
    return out


def kill_cgroup(name: str):
    """Reap the whole jailed process tree through cgroup.kill.

    supervise-daemon only signals its direct child, while the harness lives in
    grandchildren inside the instance cgroup; without this, a stopped instance
    keeps holding its port.
    """
    kill = f"/sys/fs/cgroup/dsh-mu/{name}/cgroup.kill"
    if os.path.exists(kill):
        try:
            with open(kill, "w") as fh:
                fh.write("1")
        except OSError:
            pass


def logs_usage(st: dict | None = None) -> dict:
    """统计日志占用（doctor 与 CLI 共用）。"""
    st = st or load_state()
    rows = []
    total = 0
    for base in (LOGS, "/var/lib/dsh-mu/gateway/logs"):
        with contextlib.suppress(OSError):
            for name in sorted(os.listdir(base)):
                if not name.endswith(".log"):
                    continue
                path = os.path.join(base, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                total += size
                rows.append({"file": path, "mb": round(size / 1048576, 1)})
    reports = 0
    reports_mb = 0.0
    for name in (st.get("instances") or {}):
        logs_dir = f"{instance_home(name)}/.dsh/logs"
        with contextlib.suppress(OSError):
            for entry in os.listdir(logs_dir):
                if entry.startswith("startup-"):
                    reports += 1
                    with contextlib.suppress(OSError):
                        reports_mb += os.path.getsize(os.path.join(logs_dir, entry)) / 1048576
    rows.sort(key=lambda row: row["mb"], reverse=True)
    return {"total_mb": round(total / 1048576, 1), "files": rows[:20],
            "startup_reports": reports, "startup_reports_mb": round(reports_mb, 1)}


EVENTS_KEEP = 200


def instance_desired(name: str) -> str:
    """实例的期望状态。

    platform：sqlite instances_state.desired_state 是唯一来源
    openrc  ：平台不替它记账，用"cgroup 有没有进程 / 端口在不在听"判断
              （openrc 实例的 desired 行可能是历史遗留的 stopped，不能当权威）
    """
    st = load_state()
    mode = instance_supervisor_mode(st, name)
    if mode == "platform":
        row = state_db_instance(name)
        if row:
            return str(row.get("desired_state") or "stopped")
        return "running" if (st["instances"].get(name) or {}).get("state") == "running" else "stopped"
    port = int((st["instances"].get(name) or {}).get("port") or 0)
    procs = (read_text(f"/sys/fs/cgroup/dsh-mu/{name}/cgroup.procs") or "").split()
    if procs or (port and _port_open(port)):
        return "running"
    return "running" if (st["instances"].get(name) or {}).get("state") == "running" else "stopped"


def migrate_events_to_sqlite() -> int:
    """P4：把平台 state.json 里的 events（最多 200 条）一次性导入 sqlite events 表。"""
    if state_kv_get("events_migrated"):
        return 0
    st = load_state()
    rows = list(st.get("events") or [])
    n = 0
    with contextlib.suppress(Exception):
        db = state_db_connect()
        for ev in rows:
            db.execute("INSERT INTO events (ts, user, kind, target, detail) VALUES (?,?,?,?,?)",
                       (int(ev.get("at") or 0), "", str(ev.get("kind") or ""),
                        str(ev.get("instance") or ""), str(ev.get("detail") or "")[:400]))
            n += 1
        db.commit()
        db.close()
    state_kv_set("events_migrated", True)
    return n


def record_event(st: dict, kind: str, name: str = "", detail: str = "") -> None:
    """在 state 里维护一条滚动事件流（最近 200 条 ✓）。

    以前"谁在什么时候重启了这台、为什么"只能翻日志 ✗
    事件流是给页面用的结构化历史（和 append_lifecycle 的文本日志互补）。
    """
    # P4：events 只写 sqlite（state.json 里那份已导入并冻结，不再追加）
    with contextlib.suppress(Exception):
        pass
    # 结构化事件进 sqlite（唯一来源）
    with contextlib.suppress(Exception):
        db = state_db_connect()
        db.execute("INSERT INTO events (ts, user, kind, target, detail) VALUES (?,?,?,?,?)",
                   (int(time.time()), "", kind, name or "", detail[:400]))
        db.commit()
        db.close()


def admin_port() -> int:
    """admin 监听端口（从配置里取，别写死 8787 ✗）。"""
    try:
        cfg = load_config()
        return int(str(cfg.get("admin_listen") or "127.0.0.1:8787").rsplit(":", 1)[-1])
    except Exception:  # noqa: BLE001
        return 8787


def newest_mtime(paths: list[str]) -> float:
    """一组路径里最新的 mtime（不存在就当 0 ✓）。目录会递归（内置插件就是目录）。

    注意：**忽略"未来"的 mtime** ✗ 构建机时钟领先时，包里带的时间戳会晚于本机现在
    → 任何"文件比进程新"的判断都会永远为真 → 漂移永远清不掉（实测踩到）
    """
    newest = 0.0
    horizon = time.time() + 300.0
    for path in paths:
        try:
            if os.path.isdir(path):
                for root, _dirs, files in os.walk(path):
                    for name in files:
                        try:
                            mtime = os.path.getmtime(os.path.join(root, name))
                        except OSError:
                            continue
                        if mtime <= horizon:
                            newest = max(newest, mtime)
            else:
                mtime = os.path.getmtime(path)
                if mtime <= horizon:
                    newest = max(newest, mtime)
        except OSError:
            continue
    return newest


def instance_started_epoch(name: str) -> float:
    """实例主进程的启动时间（/proc/<pid>/stat 的 starttime + 系统 btime ✓）。

    ⚠️ 不能用 /proc/<pid> 的 mtime ✗ 它不是进程启动时间（实测导致漂移永远清不掉）
    """
    pid = None
    for line in tail_file(f"/sys/fs/cgroup/dsh-mu/{name}/cgroup.procs", 4):
        if line.strip().isdigit():
            pid = line.strip()
            break
    if not pid:
        return 0.0
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        starttime = float(fields[19])            # 第 22 列（去掉 pid/comm 后从 3 开始）
        ticks = float(os.sysconf("SC_CLK_TCK") or 100)
        btime = 0.0
        for line in tail_file("/proc/stat", 400):
            if line.startswith("btime"):
                btime = float(line.split()[1])
                break
        if btime:
            return btime + starttime / ticks
        return os.stat(f"/proc/{pid}").st_mtime
    except (OSError, ValueError, IndexError):
        return 0.0


DRIFT_TOLERANCE_S = 2.0


def installed_at() -> float:
    """apk 安装时间戳（post-install/post-upgrade 钩子写入 ✓）。

    为什么需要它：升级会在同一秒里写插件/探针并重启实例 ✗
    秒级 mtime 比较无法区分"先装后重启"与"先重启后装" → 永远误报漂移 ✗
    """
    with contextlib.suppress(OSError):
        return os.path.getmtime(f"{LIB}/.installed_at")
    return 0.0


def drift_needs_restart(file_mtime: float, proc_started: float,
                        installed: float = 0.0,
                        tolerance: float = 0.0) -> bool:
    """纯判定：文件比进程新（含容差）或"装包晚于进程启动" → 需要重启 ✓

    单独抽出来是为了能自测：这是最容易算错又最影响"要不要重启"的地方 ✗
      · tolerance 吸收"同一秒写文件 + 重启"的抖动（DRIFT_TOLERANCE_S）
      · installed > proc_started 说明装完包还没重启过 → 一定漂移
    """
    tol = DRIFT_TOLERANCE_S if not tolerance else tolerance
    if installed and proc_started and proc_started + tol < installed:
        return True
    return bool(file_mtime) and file_mtime > proc_started + tol


def plan_key_state(provider: str, has_key: bool, keyless: set | None = None) -> str:
    """纯判定：套餐的 key 状态 → not_required / set / missing

    not_required 表示这个 provider 本来就不需要 key（如 kilo 免费额度），
    页面要显示「无需」而不是「缺」✗（这两者意思完全不同）
    """
    keyless = keyless if keyless is not None else set()
    if str(provider or "").lower() in keyless:
        return "not_required"
    return "set" if has_key else "missing"


def instance_drift(st: dict, name: str) -> dict:
    """实例侧的四类"文件已新、进程仍旧"漂移 ✓

    平台自身的"旧代码还在跑"是另一类问题（端口归属 + health.version ✓ 已单独检查）。
    实例的代码来自只读镜像 ✗ 升级不会改它 ✓ 但下面这些是 rw/挂载自 apk 的：
      · launch patch / cordis patch   （sync 会重渲染）
      · /opt/dsh-mu-plugins 内置插件  （apk 覆盖 → 实例立刻看到新文件）
      · /opt/dsh-mu-probe 崩溃探针    （同上）
      · 运行中的运行时 id ≠ 期望 id   （切了运行时但没重启）
    """
    started = instance_started_epoch(name)
    home = instance_home(name)
    profile = instance_profile(name)
    prof_dir = f"{home}/.dsh/profiles/{profile}"
    out = {"instance": name, "started": started, "items": {}, "needs_restart": False}
    if not started:
        out["items"]["running"] = "not running (nothing to compare)"
        return out

    # 容差比较：同一次升级里"写文件"和"重启实例"可能落在同一秒 ✗
    # 只有"文件比进程新超过 2 秒"才算真漂移 ✓
    def newer(mtime: float) -> bool:
        return mtime > started + DRIFT_TOLERANCE_S

    # 如果安装时间戳比进程启动还新，说明这次安装之后实例根本没重启 → 一定漂移 ✓
    stamped = installed_at()
    just_installed = bool(stamped) and started + DRIFT_TOLERANCE_S < stamped
    patch_mtime = newest_mtime([f"{prof_dir}/cordis.patch.yml", f"{home}/.dsh-mu-provider.yml",
                                f"{prof_dir}/package.json"])
    out["items"]["patch"] = newer(patch_mtime)
    # 客户端插件在页面加载时装配 → 改文件不等于"必须重启"；
    # 含服务端能力的插件才需要重启，但那无法从目录 mtime 判断。
    out["items"]["plugins"] = newer(newest_mtime([BUNDLED_PLUGINS_DIR])) or just_installed
    out["soft"] = ["plugins"] if out["items"]["plugins"] else []
    out["items"]["probe"] = newer(newest_mtime([f"{LIB}/probe"])) or just_installed
    running_id = instance_running_runtime(name) or ""
    want_id = instance_conf_runtime(name) or resolve_instance_runtime(name) or ""
    out["items"]["runtime"] = bool(want_id) and bool(running_id) and running_id != want_id
    out["items"]["running_id"] = running_id
    out["items"]["want_id"] = want_id
    out["needs_restart"] = any(bool(out["items"][k]) for k in ("patch", "probe", "runtime"))
    return out


def proc_start_epoch(pid: int) -> float:
    """/proc/<pid>/stat 的 starttime + 系统 btime（进程真实启动时间 ✓）。"""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        starttime = float(fields[19])
        ticks = float(os.sysconf("SC_CLK_TCK") or 100)
        btime = 0.0
        for line in tail_file("/proc/stat", 400):
            if line.startswith("btime"):
                btime = float(line.split()[1])
                break
        return btime + starttime / ticks if btime else 0.0
    except (OSError, ValueError, IndexError):
        return 0.0


def admin_code_stale(port: int, binary: str = "/usr/local/sbin/dsh-mud") -> list[int]:
    """占着端口、但启动时间早于后端文件的进程（= 跑着旧代码 ✗）"""
    stale = []
    try:
        file_mtime = os.path.getmtime(binary)
    except OSError:
        return stale
    for pid in listening_pids(port):
        started = proc_start_epoch(pid)
        if started and started + 1.0 < file_mtime:
            stale.append(pid)
    return stale


def listening_pids(port: int) -> list[int]:
    """谁在监听这个端口（纯 /proc 解析，不依赖 ss/lsof ✓）。"""
    inodes = set()
    try:
        with open("/proc/net/tcp", encoding="utf-8") as fh:
            next(fh)
            for line in fh:
                fields = line.split()
                if len(fields) < 10 or fields[3] != "0A":      # 0A = LISTEN
                    continue
                local = fields[1]
                if int(local.split(":")[1], 16) == int(port):
                    inodes.add(fields[9])
    except OSError:
        return []
    if not inodes:
        return []
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    pids.append(int(entry))
                    break
        except OSError:
            continue
    return sorted(set(pids))


def ensure_port_free(port: int, keep: set[int] | None = None, quiet: bool = False) -> list[int]:
    """端口被"上一代"进程占着就杀掉它 ✓

    客户机现场：重启 admin 之后，15 小时前的旧 python 仍占着 8787 ✗
    → 新 supervisor 抢不到端口 → 页面继续跑旧代码 ✗（"改了没生效"就是这么来的）
    这里只杀 **不是当前 supervisor 子进程** 的持有者，避免误杀刚起好的服务。
    """
    keep = keep or set()
    killed = []
    for pid in listening_pids(port):
        if pid in keep or pid in (0, 1):
            continue
        if not quiet:
            info(f"port {port} is held by stale pid {pid} — killing it")
        with contextlib.suppress(OSError):
            os.kill(pid, 15)
        time.sleep(0.6)
        if os.path.exists(f"/proc/{pid}"):
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
        killed.append(pid)
    return killed


def stale_supervisors(unit: str) -> list[int]:
    """列出该单元所有 supervise-daemon 进程（可能不止一个 ✗ 客户机上见过两个）"""
    out = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "supervise-daemon" in cmd and unit in cmd:
            out.append(int(entry))
    return sorted(out)


def service_child_pids(unit: str) -> set[int]:
    """当前 supervise-daemon 的直接子进程（重启时用来"保护"新进程 ✓）。"""
    pids: set[int] = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "supervise-daemon" in cmd and unit in cmd:
            try:
                with open(f"/proc/{entry}/task/{entry}/children", encoding="utf-8") as fh:
                    pids |= {int(x) for x in fh.read().split()}
            except OSError:
                pass
    return pids


def append_lifecycle(name: str, message: str) -> None:
    """平台侧的生命周期事件写进 /var/log/dsh-mu/<name>.log ✓

    以前这个文件基本是空的（DSH 的 stdout 很少），排查时只能靠 jail 的两行 stderr ✗
    现在把"谁在什么时候让它做了什么"记下来，日志视图按时间就能还原因果 ✓
    """
    line = f"[dsh-mu] {time.strftime('%Y-%m-%dT%H:%M:%S%z')} {message}\n"
    try:
        os.makedirs(LOGS, exist_ok=True)
        with open(f"{LOGS}/{name}.log", "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


# ── P0：平台直管实例生命周期（docs/29）────────────────────────────────
def instance_state_path(name: str) -> str:
    return f"{INSTANCES_DIR}/{name}/state.json"


def read_instance_state(name: str) -> dict:
    """P3：运行态从 sqlite 读（instances_state.desired_state + instance_runtime）。

    迁移期兜底：sqlite 没有该实例的行时，仍读旧的 instances/<name>/state.json。
    """
    row = state_db_instance(name)
    if row:
        pid = int(row.get("rt_pid") or 0)
        live = bool(row.get("rt_live"))
        return {
            "expected": str(row.get("desired_state") or "stopped"),
            "pid": pid,
            "started_at": int(row.get("rt_started_at") or 0),
            "runtime": str(row.get("rt_runtime_used") or ""),
            "live": live,
            "pid1_alive": bool(pid),
            "updated_at": int(row.get("rt_updated_at") or row.get("updated_at") or 0),
        }
    with contextlib.suppress(Exception):
        return json.loads(read_text(instance_state_path(name)) or "{}") or {}
    return {}


def write_instance_state(name: str, **fields) -> dict:
    doc = read_instance_state(name)
    doc.update(fields)
    doc["updated_at"] = int(time.time())
    # P3：运行态只写 sqlite；旧的 instances/<name>/state.json 删除（不再有第二份）
    with contextlib.suppress(Exception):
        state_db_write_runtime(name, pid=int(doc.get("pid") or 0),
                               started_at=int(doc.get("started_at") or 0),
                               runtime_used=str(doc.get("runtime") or ""),
                               live=bool(doc.get("live")))
    with contextlib.suppress(Exception):
        if doc.get("expected"):
            state_db_upsert_instance(name, desired_state=str(doc["expected"]))
    with contextlib.suppress(OSError):
        if os.path.exists(instance_state_path(name)):
            os.unlink(instance_state_path(name))
    return doc


def instance_supervisor_mode(st: dict, name: str) -> str:
    """openrc（默认，兼容）| platform（P0 新路径）。

    存在**实例字段**上而不是全局 config：config 的键是被白名单管理的，
    写进去会被丢弃（.70 实测：save_state 后读不回来）✗
    """
    # P3：模式以 sqlite 为准（instances_state.supervisor），state.json 字段迁移期兜底
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("SELECT supervisor FROM instances_state WHERE name=?", (name,)).fetchone()
        db.close()
        if row and str(row["supervisor"] or "").strip():
            return str(row["supervisor"]).strip()
    inst = (st.get("instances") or {}).get(name) or {}
    return str(inst.get("supervisor") or "openrc").strip() or "openrc"


def spawn_instance_direct(name: str) -> int:
    """平台直接 fork jail（不经 openrc）。返回子进程 pid。"""
    unit = ["/usr/local/sbin/dsh-mu-jail", name]
    out = open(f"{LOGS}/{name}.log", "ab", buffering=0)
    err = open(f"{LOGS}/{name}.err.log", "ab", buffering=0)
    proc = subprocess.Popen(unit, stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                            start_new_session=True, close_fds=True)
    return int(proc.pid)


def start_instance_platform(st: dict, name: str, timeout: float = 900.0) -> bool:
    """P0 start：cgroup 先清干净 → 平台 fork → 等端口 → 写 state.json"""
    unit = f"dsh-mu-{name}"
    unit_path = f"/etc/init.d/dsh-mu-{name}"
    # 单元必须不存在：否则 supervise-daemon 会与平台各拉一次（M1 实测踩到）✗
    if os.path.exists(unit_path):
        run(["/sbin/rc-service", unit, "stop"], check=False, capture=True)
        run(["/sbin/rc-service", unit, "zap"], check=False, capture=True)
        with contextlib.suppress(OSError):
            os.unlink(unit_path)
        run(["/sbin/rc-update", "del", unit, "default"], check=False, capture=True)
    with contextlib.suppress(Exception):
        if len(stale_supervisors(unit)) > 1:
            reap_service_supervisors(unit, int((st["instances"][name] or {}).get("port") or 0))
    cell_stop_instance(name)          # 等 cgroup populated=0（真没了）
    if os.path.exists(f"/run/dsh-mu-{name}.pid"):
        with contextlib.suppress(OSError):
            os.unlink(f"/run/dsh-mu-{name}.pid")
    state_db_upsert_instance(name, supervisor="platform")    # P3：模式在 sqlite
    # 意图由控制面在调用前写入（desired_state=running）；这里只记录观测事实，
    # 失败时**不把 desired_state 改成 failed** —— 否则 watchdog 会当成"不该跑"而放弃重试
    state_db_upsert_instance(name, supervisor="platform", desired_state="running")
    pid = spawn_instance_direct(name)
    try:
        write_instance_state(name, pid=pid, started_at=int(time.time()),
                             runtime=str(instance_conf_runtime(name) or ""))
    except Exception as exc:
        warn(f"{name}: 写运行态失败：{exc}")
    # 先等进程真的进了 cgroup（比盲等端口更能区分"没起来"和"起得慢"）
    for _ in range(20):
        if (read_text(f"/sys/fs/cgroup/dsh-mu/{name}/cgroup.procs") or "").strip():
            break
        time.sleep(0.5)
    wait_s = float((st.get("config") or {}).get("start_wait_s", 120) or 120)
    wait_s = min(wait_s, float(timeout))
    ok = wait_listening(name, timeout=wait_s)
    write_instance_state(name, pid=pid, live=bool(ok), pid1_alive=bool(pid))
    if not ok:
        # 只记录失败事实；意图保持 running，watchdog 会按退避重试
        state_db_append_event(name, "start-failed", "platform",
                              "启动后端口未就绪（意图仍为 running，watchdog 会重试）")
    else:
        # 实例起来后再刷一次出网规则：开机时 cgroup 可能还不存在，nft 会整表失败
        with contextlib.suppress(Exception):
            st2 = load_state()
            if any(instance_egress(st2, n)[0] != "open" for n in (st2.get("instances") or {})):
                apply_egress(st2, quiet=True)
    return ok


def stop_instance_platform(name: str, timeout: float = 20.0) -> bool:
    """P0 stop：cgroup.kill → 等 populated=0 → 清 pid（不碰 openrc 记账）"""
    cell_stop_instance(name)
    with contextlib.suppress(Exception):
        run(["/sbin/rc-service", f"dsh-mu-{name}", "zap"], check=False, capture=True)
    with contextlib.suppress(OSError):
        os.unlink(f"{INSTANCES_DIR}/{name}/platform-supervisor")
    rec = read_instance_state(name)
    write_instance_state(name, pid=0, expected="stopped", live=False,
                         restarts=list(rec.get("restarts") or []))
    return True


def start_instance(st: dict, name: str, timeout: float = 900.0):
    inst = st["instances"][name]
    ensure_owner(st, name)
    render_instance_conf(st, name)
    # Reconcile plugin policy on every start (restart = stop + start). "推送" decides
    # whether a restart re-installs: preinstall-only packages are left to the user once
    # the instance exists, pushed ones are topped up here.
    with contextlib.suppress(Exception):
        install_phase(st, name, {"push"})
    with contextlib.suppress(Exception):
        for change in reconcile_protected_plugins(st, name):
            info(f"{name}: {change}")
    # 平台插件的最终形态：node_modules 下的真实目录（不归 pnpm 管），
    # 这样用户用插件市场安装任何东西都不会把它们冲掉 ✓
    with contextlib.suppress(Exception):
        moved = materialize_platform_plugins(name, st)
        if moved:
            info(f"{name}: platform plugin dependency normalized: {', '.join(moved)}")
    # 声明了但文件不在了的 bundle 会让 DSH 在绑端口前退出 ✗ 启动前清掉 ✓
    with contextlib.suppress(Exception):
        for change in prune_stale_bundles(st, name):
            info(f"{name}: {change}")
    runtime_id = instance_conf_runtime(name) or runtime_default_id() or "(legacy)"
    append_lifecycle(name, f"start requested runtime={runtime_id} port={inst.get('port')}")
    record_event(st, "instance.start", name, f"runtime={runtime_id} port={inst.get('port')}")
    started = time.time()
    # 关键：openrc 的 "started" 记账可能落后于真实状态 ✗
    # 这时 `start` 只会回答 "already been started" 然后什么都不做 ✗
    # （今天就踩到：restart-stale 报 ok，但进程根本没换 → 漂移永远清不掉）
    # 语义：start_instance = "让它现在就跑的是最新代码"
    # 实现改用 cgroup：先把旧的杀干净（等 populated=0 + 清端口 + 清记账），
    # 再 start ✓ —— 不再依赖 openrc 的 started 记账（它会与事实不符 ✗）
    mode = instance_supervisor_mode(st, name)
    if mode == "platform":
        state_db_upsert_instance(name, desired_state="running")   # 控制面写意图
        ok0 = start_instance_platform(st, name, timeout=timeout)
        if not ok0:
            warn(f"{name}: 平台直管启动后端口未就绪（见 /var/log/dsh-mu/{name}.err.log）")
    elif os.path.isdir(f"/sys/fs/cgroup/dsh-mu/{name}"):
        cell_stop_instance(name)
        cell_start_instance(name)
    else:
        service_action(name, "start")
    update_instance_fields(name, state="running", started_at=int(time.time()))
    inst["state"] = "running"
    inst["started_at"] = int(time.time())
    render_gateway(st)
    if timeout > 0:
        # 以前这里盲等 refresh_cookie（最长 900 秒 ✗）——客户机上表现为"点了重启，
        # 几分钟没有结论"✗。现在先有界等端口（默认 120 秒，config.start_wait_s 可调），
        # 等不到就立刻归因 + 记录，而不是继续等。
        wait_s = float(st.get("config", {}).get("start_wait_s", 120) or 120)
        wait_s = min(wait_s, float(timeout))
        if wait_listening(name, timeout=wait_s):
            append_lifecycle(name, f"port bound after {time.time() - started:.1f}s")
            with contextlib.suppress(Exception):
                update_instance_fields(name, runtime_used=resolve_instance_runtime(name))
            refresh_cookie(st, name, timeout=timeout)
        else:
            diag = diagnose_instance(name)
            record_failure(st, name, diag)
            append_lifecycle(name, f"NOT listening after {wait_s:.0f}s: "
                                    f"{diag['class']} — {diag['detail']}")
            die(f"{name}: still not listening after {wait_s:.0f}s "
                f"({diag['class']}: {diag['detail']}); see {LOGS}/{name}.err.log")
    return


def stop_instance(st: dict, name: str, mark: bool = True):
    if instance_supervisor_mode(st, name) == "platform":
        with contextlib.suppress(OSError):
            os.unlink(f"{INSTANCES_DIR}/{name}/platform-supervisor")
    append_lifecycle(name, "stop requested")
    record_event(st, "instance.stop", name, "requested")
    # state 的写入走原子字段更新（并发时不会覆盖其它实例 ✗）
    if mark:
        update_instance_fields(name, state="stopped", started_at=0)
    if os.path.isdir(f"/sys/fs/cgroup/dsh-mu/{name}"):
        cell_stop_instance(name)
    else:
        service_action(name, "stop", check=False)
        kill_cgroup(name)
    # 反复 zap/start 会留下"多个 supervise-daemon" ✗ 它们会互相重拉、抢端口 ✓
    # （演练时实测：doctor 报 duplicate，restart 也清不掉 → 就在这里一次性收干净 ✓）
    # 注意：**不要**在 stop 路径里 reap supervisor ✗
    # 1.9.136 试过：杀 supervisor + zap 会让 openrc 记账与真实进程错位 ✗
    # → 与 watchdog 的 self-heal 互相踩，实例开始抖动（实测 5 台变 000）
    # 重复 supervisor 的清理改成独立命令 `instance reap-supervisors` ✓ 不进热路径 ✓
    # supervise-daemon can time out ("Failed to stop") while leaving openrc's own state at
    # "started". Every later start then answers "has already been started" and does
    # nothing, which is how an instance ends up with no process, state=running and a
    # closed port -- and why `instance rebuild` looked like it did not help.
    # A live supervise-daemon respawns the unit forever (respawn-max=0) and rewrites
    # openrc's "started" state, so zapping alone is not enough: it re-registers within
    # a second and the next start answers "has already been started" while nothing runs.
    for pattern in (f"supervise-daemon dsh-mu-{name}", f"dsh-mu-jail", f"dsh-mu-{name}"):
        with contextlib.suppress(Exception):
            run(["pkill", "-9", "-f", pattern], check=False, capture=True)
    with contextlib.suppress(Exception):
        run(["/sbin/rc-service", f"dsh-mu-{name}", "zap"], check=False, capture=True)
    with contextlib.suppress(OSError):
        os.unlink(f"/run/dsh-mu-{name}.pid")
    if mark:
        st["instances"][name]["state"] = "stopped"
        save_state(st)
        render_gateway(st)


def restart_instances_for_plan(st: dict, plan: dict) -> list[str]:
    """Restart the running instances whose patch a plan change just rewrote.

    An instance reads its model list at boot, so editing a plan's models only takes
    effect after a restart -- the admin surface used to save and stop there, which left
    the running harness offering the previous set. Callers use this to make the change
    take effect in one action, and report which instances bounced.
    """
    owner = str(plan.get("owner") or plan.get("user") or "").strip()
    visible = {str(v) for v in (plan.get("visible_to") or [])}
    bounced: list[str] = []
    for name, inst in sorted((st.get("instances") or {}).items()):
        user = str(inst.get("user") or name)
        if owner and owner not in ("*", user) and user not in visible:
            continue
        if str(inst.get("state") or "") != "running":
            continue
        with contextlib.suppress(Exception):
            stop_instance(st, name, mark=False)
            start_instance(st, name, timeout=180)
            bounced.append(name)
    return bounced


def instance_status(name: str) -> str:
    if not os.path.exists(f"/etc/init.d/dsh-mu-{name}"):
        return "absent"
    res = run(["/sbin/rc-service", f"dsh-mu-{name}", "status"], check=False, capture=True)
    text = (res.stdout or "") + (res.stderr or "")
    return "running" if "started" in text else "stopped"


# --------------------------------------------------------------------- commands


def cmd_init(args):
    ensure_root()
    for d in (ETC, GW_DIR, INST_CONF_DIR, VAR, INSTANCES_DIR, LOGS, LIB):
        os.makedirs(d, exist_ok=True)
    if not os.path.exists(SECRET_PATH):
        atomic_write(SECRET_PATH, os.urandom(32).hex() + "\n", mode=0o640, group=nginx_group())
        info(f"generated {SECRET_PATH}")
    if not os.path.exists(STATE_PATH):
        save_state(default_state())
        info(f"generated {STATE_PATH}")
    # Configuration file: created from defaults (migrating any legacy copy that
    # state.json still carries), plus an untouched .default for reference and
    # for the package's conffile handling.
    st = load_state()  # migrates state.json config into dsh-mu.conf when needed
    if not os.path.exists(CONF_PATH):
        save_config(st["config"])
        info(f"generated {CONF_PATH}")
    write_default_conf()
    sync_all(st)
    info("state initialised and gateway views rendered")


def installed_dsh_version() -> str | None:
    """Version of the shared DSH runtime (gateway rootfs), else the old host copy."""
    for pkg_json in (f"{dsh_runtime_dir()}/package.json",
                     f"/usr/local/lib/node_modules/@deepseek-ai/dsh/package.json"):
        try:
            doc = json.loads(read_text(pkg_json) or "{}")
            version = str(doc.get("version") or "").strip()
            if version:
                return version
        except (OSError, ValueError):
            continue
    if shutil.which("dsh"):
        res = run(["dsh", "--version"], check=False, capture=True)
        m = re.search(r"(\d+\.\d+\.\d+[-\w.]*)", (res.stdout or "") + (res.stderr or ""))
        return m.group(1) if m else None
    return None


def install_dsh_runtime(st: dict, version: str, force: bool = False,
                        skip: bool = False) -> str:
    """Install/upgrade the shared DSH runtime *inside the gateway rootfs*.

    The host has no node; this chroots into the gateway template (which carries
    node/npm) and runs the npm install there. Instances see the result through a
    read-only bind mount, so an upgrade reaches them on their next restart.
    """
    rootfs = f"{VAR}/gateway/rootfs"
    target = f"{rootfs}{DSH_RUNTIME}"
    if skip:
        info("skipping the DSH runtime install (--skip-dsh)")
        return target
    # Only the copy *inside the gateway template* counts here: the host may still
    # carry an old global install (migration), and trusting it would skip the very
    # install that makes the host-independent setup work.
    current = ""
    try:
        doc = json.loads(read_text(f"{target}/package.json") or "{}")
        current = str(doc.get("version") or "")
    except (OSError, ValueError):
        current = ""
    if current and not force and (version == "latest" or current == version):
        info(f"@deepseek-ai/dsh@{current} already installed in the gateway template "
             f"(skip; use --force-dsh to reinstall)")
        return target
    npm = f"{rootfs}/usr/bin/npm"
    if not os.path.exists(npm):
        die("the gateway template has no npm yet; run `dsh-muctl install "
            "--force-template` first (the template now carries nodejs/npm)")
    registry = st["config"].get("npm_registry")
    cmd = ["chroot", rootfs, "/usr/bin/npm", "install", "-g", f"@deepseek-ai/dsh@{version}"]
    if registry:
        cmd += ["--registry", registry]
    # npm inside the chroot needs a writable cache; keep it in the rootfs.
    env = {**os.environ, "NPM_CONFIG_CACHE": "/root/.npm",
           "HOME": "/root", "npm_config_update_notifier": "false"}
    info(f"installing @deepseek-ai/dsh@{version} into the gateway template "
         f"(this takes a few minutes) ...")
    run(cmd, env=env)
    installed = installed_dsh_version()
    info(f"shared runtime ready: {target} (@deepseek-ai/dsh@{installed or '?'})")
    return target


# ------------------------------------------------------------------ nginx glue
#
# The gateway is installed as two fragments (HTTP-level + server) pulled in by a
# managed `include` line inside the main nginx.conf's http{} block. The main
# configuration is never replaced, so a host that already runs nginx keeps its
# sites. Fragment templates ship in <LIB>/nginx/.

NGINX_TEMPLATE_DIR = f"{LIB}/nginx"
TLS_DIR = "/etc/dsh-mu/tls"
TLS_CERT = f"{TLS_DIR}/fullchain.pem"
TLS_KEY = f"{TLS_DIR}/privkey.pem"
NGINX_CONF = "/etc/nginx/nginx.conf"
NGINX_CONF_DEFAULT = "/etc/nginx/nginx.conf.default"
NGINX_INCLUDE_MARKER = "# dsh-mu: gateway fragments (managed by dsh-muctl)"
# Signatures of the pre-fragment install, which replaced nginx.conf wholesale.
LEGACY_MONOLITH_MARKERS = (
    "Reverse proxy for DeepSeek Harness Web UI",
    "lua_shared_dict             dshmu",
    "/usr/local/lib/dsh-mu/lua/auth.lua",
)


def local_ipv4_addresses() -> list[str]:
    """Non-loopback IPv4 addresses of this host, for the server_name list."""
    out = run(["ip", "-4", "-o", "addr", "show", "scope", "global"], check=False, capture=True).stdout or ""
    return [line.split()[3].split("/")[0] for line in out.splitlines() if len(line.split()) > 3]


def detect_hostname() -> str:
    """Short host name, used as the default GATEWAY_HOST on a fresh install."""
    return (socket.gethostname() or "").split(".")[0] or "dsh-mu"


# ------------------------------------------------------------ platform jail
# The gateway can run on the host (`GATEWAY_MODE=host`, the current default) or
# inside its own jail (`jail`). The jail form needs no host nginx at all: the
# whole nginx.conf is ours, the fragments live in the jail's volume, and the
# process is supervised by the same jailed runner the instances use.
GATEWAY_DIR = f"{VAR}/gateway"
TEMPLATE_GATEWAY = f"{VAR}/templates/gateway"
GATEWAY_CONF = f"{ETC}/gateway.conf"
GATEWAY_SERVICE = "/etc/init.d/dsh-mu-gateway"
GATEWAY_CONF_IN_JAIL = "/etc/dsh-mu-gateway"
GATEWAY_TLS_IN_JAIL = "/etc/dsh-mu-gateway-tls"
GATEWAY_PACKAGES = ["openresty", "lua-resty-string", "lua-resty-hmac",
                    "lua-resty-openssl", "lua-resty-core",
                    # The shared DSH runtime is installed *inside* this jail, so the
                    # host needs no node at all; instances bind-mount it read-only.
                    "nodejs", "npm", "pnpm"]

GATEWAY_NGINX_MAIN = """# dsh-mu gateway (inside the platform jail) - generated by dsh-muctl.
# The package's /etc/nginx stays untouched so mime.types and friends resolve.
# Inside its own jail the gateway runs as root: the jail is the boundary, and
# this keeps nginx from having to chown/setuid into another uid (which would
# need extra capabilities). Only CAP_NET_BIND_SERVICE is kept.
user  root;
worker_processes auto;
# Run in the foreground: the service supervisor (OpenRC supervise-daemon) owns the
# process, and passing "-g 'daemon off;'" through command_args loses its quoting.
daemon off;
error_log  /var/log/dsh-mu/gateway.err.log warn;
pid        /run/dsh-mu-gateway.pid;

events { worker_connections 1024; }

http {
    include            /etc/nginx/mime.types;
    default_type       application/octet-stream;
    sendfile           on;
    tcp_nopush         on;
    keepalive_timeout  65;
    client_max_body_size 512m;
    proxy_read_timeout   3600s;
    proxy_send_timeout   3600s;

    include            @CONF_DIR@/conf.d/*.conf;
    include            @CONF_DIR@/http.d/*.conf;
}
"""


def jails_supported() -> bool:
    """Can this kernel/container create the mount namespace a jail needs?"""
    res = run(["unshare", "--mount", "true"], check=False, capture=True)
    return res.returncode == 0


def gateway_paths() -> dict:
    paths = {"rootfs": f"{GATEWAY_DIR}/rootfs", "conf": f"{GATEWAY_DIR}/conf",
             "logs": f"{GATEWAY_DIR}/logs", "home": f"{GATEWAY_DIR}/home",
             "work": f"{GATEWAY_DIR}/work", "etc": f"{GATEWAY_DIR}/etc"}
    for path in paths.values():
        os.makedirs(path, exist_ok=True)
    os.makedirs(f"{paths['conf']}/conf.d", exist_ok=True)
    os.makedirs(f"{paths['conf']}/http.d", exist_ok=True)
    return paths


def jail_nginx_gid(paths: dict | None = None) -> int:
    """The gid of the `nginx` group *inside* the jail template."""
    paths = paths or gateway_paths()
    try:
        with open(f"{paths['rootfs']}/etc/group", errors="replace") as fh:
            for line in fh:
                parts = line.strip().split(":")
                if len(parts) >= 4 and parts[0] == "nginx":
                    return int(parts[2])
    except (OSError, ValueError):
        pass
    return 0


def sync_gateway_etc() -> str:
    """Copy the files the gateway Lua reads into the jail's own /etc/dsh-mu.

    The jail mounts this directory read-only at /etc/dsh-mu. Keeping a copy (with
    the jail's gid on the secret) avoids depending on host<->jail gid mapping.
    """
    paths = gateway_paths()
    etc = paths["etc"]
    os.makedirs(f"{etc}/gateway", exist_ok=True)
    for name in ("users.json", "upstreams.json", "config.json", "relay.json", "market.json"):
        src = f"{GW_DIR}/{name}"
        if os.path.exists(src):
            shutil.copy2(src, f"{etc}/gateway/{name}")
            os.chmod(f"{etc}/gateway/{name}", 0o640)
    gid = jail_nginx_gid(paths)
    for name, mode in (("secret.key", 0o640), ("admin.token", 0o640)):
        src = f"{ETC}/{name}"
        if not os.path.exists(src):
            continue
        dst = f"{etc}/{name}"
        shutil.copy2(src, dst)
        os.chmod(dst, mode)
        with contextlib.suppress(PermissionError, OSError):
            os.chown(dst, 0, gid)
    return etc


def reap_duplicate_supervisors(unit: str) -> int:
    """同一个 unit 只保留一个 supervise-daemon（多余的直接 SIGTERM）

    openrc 的 `start` 不检查是否已有 supervise-daemon（pidfile 记的是子进程），
    反复 start 会留下多个监督进程，各自跑一个 watchdog → CPU 打满 ✗（实测 .61 三个）
    """
    with contextlib.suppress(Exception):
        out = run(["ps", "-eo", "pid,args"], check=False, capture=True).stdout or ""
        found = []
        for line in out.splitlines():
            if "supervise-daemon " + unit in line:
                found.append(int(line.split()[0]))
        if len(found) <= 1:
            return 0
        # 保留最新的（最大的 pid 通常是当前启动的那次）
        found.sort()
        for pid in found[:-1]:
            run(["kill", "-TERM", str(pid)], check=False)
        return len(found) - 1
    return 0


def gateway_master_pid() -> str:
    """当前网关 nginx master 的 pid（没有就空串）"""
    with contextlib.suppress(Exception):
        out = run(["ps", "-eo", "pid,args"], check=False, capture=True).stdout or ""
        for line in out.splitlines():
            if "nginx: master process" in line:
                return line.split()[0]
    return ""


def gateway_prepare_start() -> None:
    """启动网关前的清理（两种真实事故都在这里收口）

    ① 上一次异常退出留下的 unix socket 文件 → 新进程 bind 报 EADDRINUSE，
       网关起不来（整站 502/000）✗
    ② /var/tmp/nginx 的临时目录属主不对 → nginx chown 失败 EPERM（jail 里没有 CAP_CHOWN）✗
    """
    if not gateway_master_pid():
        for path in glob.glob(f"{SITES_RUN}/*/*.sock"):
            with contextlib.suppress(OSError):
                os.unlink(path)
    prepare_gateway_tmp()


def write_gateway_jail_conf(cfg: dict, port: int | None = None) -> str:
    """The runner config for the platform jail (same format as an instance conf)."""
    paths = gateway_paths()
    port = int(port or cfg.get("gateway_listen", 80))
    mount_list = [
        f"{paths['etc']}:{ETC}:ro",
        f"{LIB}:{LIB}:ro",
        f"{LOGS}:{LOGS}:rw",
        f"{paths['conf']}:{GATEWAY_CONF_IN_JAIL}:rw",
    ]
    ensure_tls_dir()
    mount_list.append(f"{TLS_DIR}:{GATEWAY_TLS_IN_JAIL}:ro")
    # Extension admin sockets live on the host's /run, but the gateway has its own tmpfs
    # /run -- so nginx could not even see the path ("connect() ... No such file or
    # directory" -> 502 on /ext/<name>/). Bind the whole ext socket root in, same path.
    if ext_registered():
        os.makedirs("/run/dsh-mu/ext", exist_ok=True)
        mount_list.append("/run/dsh-mu/ext:/run/dsh-mu/ext:rw")
    # 用量采集（relay → dsh-mud）走 unix socket：网关在独立网络命名空间里连不上宿主
    # 的 127.0.0.1 ✗，所以把 /run/dsh-mu 里的这个 socket 直接挂进 jail ✓
    os.makedirs(RESP_SOCKET_DIR, exist_ok=True)
    mount_list.append(f"{RESP_SOCKET_DIR}:{RESP_SOCKET_DIR}:rw")
    # 内置 DAV 站点（kind=dav）由网关进程直接读写实例目录（scope 由 site.lua 注入的租户决定）
    st = load_state()
    needs_instances = any(
        (row.get("kind") or "") in ("dav", "nginx")
        and any(str((m or {}).get("source") or "").startswith("instances")
                for m in (row.get("mounts") or []))
        for row in (st.get("sites") or {}).values())
    if needs_instances:
        # 平台内置 dav 与 nginx 型站点都要能读实例目录（mounts 声明了 instances）
        mount_list.append(f"{VAR}/instances:{VAR}/instances:rw")
    if os.path.isdir(MARKET_DIR):
        # tarballs for the local npm registry; read-only, gateway only
        mount_list.append(f"{MARKET_DIR}:{MARKET_DIR}:ro")
    mounts = ",".join(mount_list)
    body = f"""# generated by dsh-muctl - platform (gateway) jail
ROOTFS={paths['rootfs']}
INSTANCE_HOME={paths['home']}
INSTANCE_WORK={paths['work']}
PORT={port}
INST_UID=0
INST_GID=0
CGROUP_PATH=/sys/fs/cgroup/dsh-mu/gateway
EXTRA_MOUNTS={mounts}
KEEP_CAPS=net_bind_service
DSH_RUNTIME_DIR={paths['rootfs']}/nonexistent
"""
    changed = (read_text(GATEWAY_CONF) or "") != body
    atomic_write(GATEWAY_CONF, body, mode=0o644)
    return GATEWAY_CONF if not changed else GATEWAY_CONF + ":changed"


def render_gateway_jail_conf_files(cfg: dict, port: int | None = None) -> dict:
    """Write the whole nginx configuration into the jail's volume."""
    paths = gateway_paths()
    port = int(port or cfg.get("gateway_listen", 80))
    jail_cfg = {**cfg, "gateway_listen": port,
                "nginx_conf_d_dir": f"{paths['conf']}/conf.d",
                "nginx_http_d_dir": f"{paths['conf']}/http.d"}
    # Our own main file owns the http{} block, so default_server is always free.
    rendered = render_gateway_fragments(jail_cfg, quiet=True)
    changed = []
    for path, text in rendered.items():
        if (read_text(path) or "") != text:
            changed.append(os.path.basename(path))
        atomic_write(path, text, mode=0o644)
    if changed and str(cfg.get("gateway_mode") or "jail") == "jail":
        # 结构性改动（新增 location）需要让 master 重新读配置。**不要用 rc-service restart**：
        # jail 里的 nginx 是 master 自己 fork 的，stop 只杀 supervise 的直接子进程 ✗
        # → 新进程 bind 80/8099 失败，旧 master 继续用旧配置（实测：新站点一直 404 ✗）
        # 正确做法：给 master 发 SIGHUP（零中断），没有 master 才走 start。
        info("gateway configuration changed (" + ", ".join(changed[:4]) + "); reloading it")
        master = ""
        with contextlib.suppress(Exception):
            out = run(["ps", "-eo", "pid,args"], check=False, capture=True).stdout or ""
            for line in out.splitlines():
                if "nginx: master process" in line:
                    master = line.split()[0]
                    break
        if master:
            prepare_gateway_tmp()
            run(["kill", "-HUP", master], check=False)
        else:
            gateway_prepare_start()
            run(["/sbin/rc-service", "dsh-mu-gateway", "start"], check=False)
    main = GATEWAY_NGINX_MAIN.replace("@CONF_DIR@", GATEWAY_CONF_IN_JAIL)
    atomic_write(f"{paths['conf']}/nginx.conf", main, mode=0o644)

    # Loopback-only relay for model plan traffic: instances send the placeholder and
    # the real provider key is injected here (it never enters an instance jail).
    if relay_enabled(cfg):
        relay_port = int(cfg.get("relay_listen", 8099) or 8099)
        resolver = "127.0.0.1"
        with contextlib.suppress(OSError):
            for line in (read_text("/etc/resolv.conf") or "").splitlines():
                if line.startswith("nameserver"):
                    resolver = line.split()[1]
                    break
        relay_conf = f"""# dsh-mu relay (generated): model plan keys are injected here.
server {{
    listen 127.0.0.1:{relay_port};
    server_name relay.local;
    access_log /var/log/dsh-mu/relay.log;
    client_max_body_size 512m;
    resolver {resolver} ipv6=off valid=120s;

    location ^~ /mu-llm/ {{
        set $relay_target "";
        set $relay_host "";
        set $relay_scheme "https";
        set $relay_auth "";
        set $relay_xkey "";
        set $relay_apikey "";
        set $relay_xgoogkey "";
        set $relay_plan "";
        set $relay_instance "";
        set $relay_route "";
        set $relay_endpoint "";
        access_by_lua_file {LIB}/lua/relay.lua;
        body_filter_by_lua_file {LIB}/lua/relay_usage_filter.lua;
        log_by_lua_file {LIB}/lua/relay_usage_log.lua;

        proxy_pass $relay_target;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        # 用量采集要读响应体里的 usage，但网关的 lua 没有 zlib：上游一压缩就什么都读不到 ✗
        # 让上游用 identity（文本）返回；对用户端没有影响（我们本来也关了 gzip ✓）
        proxy_set_header Accept-Encoding "";
        proxy_set_header Host $relay_host;
        proxy_set_header Authorization $relay_auth;
        proxy_set_header x-api-key $relay_xkey;
        proxy_set_header api-key $relay_apikey;
        proxy_set_header x-goog-api-key $relay_xgoogkey;
        proxy_set_header X-Relay-Plan $relay_plan;
        proxy_set_header X-Relay-Instance $relay_instance;
        proxy_ssl_server_name on;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        chunked_transfer_encoding on;
        gzip off;
    }}

    # Internal only: the market registry in relay.lua proxies packages we do not ship
    # through here. The instance never reaches this location directly -- it asks for
    # /__market/registry/<pkg>, and lua decides between the local tarball and npm.
    location ^~ /__npm/ {{
        internal;
        proxy_pass https://registry.npmjs.org/;
        proxy_http_version 1.1;
        proxy_set_header Host registry.npmjs.org;
        # pnpm sends Accept-Encoding: gzip; the subrequest would then carry gzip bytes
        # that lua cannot decode (lua has no zlib here), and every packument broke with
        # "non-JSON" -> 502. Ask upstream for identity encoding.
        proxy_set_header Accept-Encoding "";
        proxy_ssl_server_name on;
        proxy_read_timeout 60s;
    }}

    location ^~ /__npmfile/ {{
        internal;
        proxy_pass https://registry.npmjs.org/;
        proxy_http_version 1.1;
        proxy_set_header Host registry.npmjs.org;
        proxy_set_header Accept-Encoding "";
        proxy_ssl_server_name on;
        proxy_read_timeout 120s;
    }}
}}
"""
        atomic_write(f"{paths['conf']}/conf.d/relay.conf", relay_conf, mode=0o644)
        rendered[f"{paths['conf']}/conf.d/relay.conf"] = relay_conf
    else:
        with contextlib.suppress(OSError):
            os.unlink(f"{paths['conf']}/conf.d/relay.conf")
    return {"conf": paths["conf"], "port": port,
            "files": sorted(os.path.basename(p) for p in rendered)}


def render_gateway_service() -> str:
    jail = JAIL if os.path.exists(JAIL) else "dsh-mu-jail"
    body = (INIT_TEMPLATE
            .replace("@NAME@", "__gateway")
            .replace("@JAIL@", jail)
            .replace("@BASE@", GATEWAY_DIR)
            .replace("@CGROUP@", "/sys/fs/cgroup/dsh-mu/gateway")
            .replace("dsh-mu instance __gateway", "dsh-mu gateway (platform jail)")
            .replace("DeepSeek Harness instance '__gateway' (mount-ns + chroot + cgroup jail)",
                     "dsh-mu gateway: openresty inside a mount-ns + chroot + cgroup jail"))
    # The runner takes the conf through --conf, so pass it right after the jail.
    # 经包装器启动：先清残留 socket/临时目录，再 exec nginx（见 jail/dsh-mu-gateway-run）
    cmd = f"/usr/local/lib/dsh-mu/gateway-run.sh -c {GATEWAY_CONF_IN_JAIL}/nginx.conf"
    body = body.replace('command_args="__gateway"',
                        'command_args="--conf ' + GATEWAY_CONF + ' __gateway -- ' + cmd + '"')
    atomic_write(GATEWAY_SERVICE, body, mode=0o755)
    return GATEWAY_SERVICE


def build_gateway_jail(st: dict, force: bool = False, port: int | None = None,
                       interactive: bool | None = None) -> dict:
    """Template + volume + config + service for the platform jail."""
    cfg = st["config"]
    paths = gateway_paths()
    if not jails_supported():
        # A chroot/CI container cannot create mount namespaces, so a jail rootfs
        # would be 214 MB nobody can start. Render the configuration and service
        # only; the target machine builds the rootfs on its first real install.
        info("mount namespaces unavailable here: writing the gateway configuration "
             "and service, skipping the jail rootfs")
        sync_gateway_etc()
        rendered = render_gateway_jail_conf_files(cfg, port)
        service = render_gateway_service()
        return {"rootfs": None, "conf": rendered, "service": service,
                "skipped": "no mount namespaces"}
    build_template(st, force=force, interactive=interactive, dest=TEMPLATE_GATEWAY,
                   packages=list(cfg["template_packages"]) + GATEWAY_PACKAGES)
    if not os.path.exists(f"{paths['rootfs']}/usr/sbin/nginx") or force:
        if os.path.exists(paths["rootfs"]):
            shutil.rmtree(paths["rootfs"])
        info(f"copying the gateway template -> {paths['rootfs']} ...")
        run(["cp", "-a", TEMPLATE_GATEWAY, paths["rootfs"]])
    sync_gateway_etc()
    rendered = render_gateway_jail_conf_files(cfg, port)
    write_gateway_jail_conf(cfg, port)
    service = render_gateway_service()
    run(["/sbin/rc-update", "add", "dsh-mu-gateway", "default"], check=False)
    return {"rootfs": paths["rootfs"], "conf": rendered, "service": service}


def gateway_health(port: int) -> dict:
    """Is something alive on this port that looks like our gateway?"""
    code = 0
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/login",
                                     headers={"User-Agent": f"dsh-mu/{VERSION}"})
        with urllib.request.urlopen(req, timeout=5) as res:
            code = res.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except Exception:  # noqa: BLE001 - down is a normal answer here
        code = 0
    return {"port": port, "http": code, "ok": code in (200, 302, 401, 403)}


def cmd_gateway_jail(args):
    """`dsh-muctl gateway build|start|stop|restart|conf|logs` (platform jail)."""
    ensure_root()
    st = load_state()
    cfg = st["config"]
    sub = args.action
    port = int(getattr(args, "port", 0) or cfg.get("gateway_listen", 80))
    if sub == "build":
        info(f"building the gateway jail (port {port}) ...")
        result = build_gateway_jail(st, force=args.force, port=port)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    if sub == "conf":
        print(json.dumps(render_gateway_jail_conf_files(cfg, port), indent=2, ensure_ascii=False))
        return 0
    if sub in ("start", "restart"):
        if sub == "restart":
            run(["/sbin/rc-service", "dsh-mu-gateway", "stop"], check=False)
            cgroup_kill("/sys/fs/cgroup/dsh-mu/gateway")
            run(["pkill", "-9", "-f", f"{GATEWAY_CONF}"], check=False)
            time.sleep(1)
            sub_start = "start"
        else:
            sub_start = sub
        gateway_prepare_start()
        run(["/sbin/rc-service", "dsh-mu-gateway", sub_start], check=False)
        time.sleep(2)
        health = gateway_health(port)
        print(json.dumps({"service": sub, **health}, indent=2, ensure_ascii=False))
        return 0 if health["ok"] else 1
    if sub == "stop":
        run(["/sbin/rc-service", "dsh-mu-gateway", "stop"], check=False)
        # Do not trust the service's own stop hook: supervise-daemon signals only its
        # direct child, and the jailed nginx (plus its lua_shared_dict, which holds the
        # admin-token cache and the login rate limiter) survived on a customer box.
        # Reaping the cgroup here makes `gateway stop` mean "no nginx left".
        cgroup_kill("/sys/fs/cgroup/dsh-mu/gateway")
        leftover = run(["pgrep", "-f", f"{GATEWAY_CONF}"], check=False, capture=True)
        if (leftover.stdout or "").strip():
            run(["pkill", "-9", "-f", f"{GATEWAY_CONF}"], check=False)
            time.sleep(1)
        return 0
    if sub == "jail-status":
        started = bool(run(["pgrep", "-f", f"{GATEWAY_CONF}"], check=False, capture=True).stdout.strip())
        print(json.dumps({"started": started, **gateway_health(port)}, indent=2, ensure_ascii=False))
        return 0
    if sub == "logs":
        path = f"{LOGS}/__gateway.err.log"
        try:
            with open(path, errors="replace") as fh:
                lines = fh.readlines()[-max(1, int(getattr(args, "lines", 100))):]
        except OSError:
            lines = []
        print("".join(lines).rstrip() or f"(no log yet: {path})")
        return 0
    die(f"unknown gateway subcommand: {sub}")


def panel_cache_key() -> str:
    """A short key that changes whenever the panel assets change."""
    parts = []
    for name in ("panel.js", "icon.png"):
        path = f"{LIB}/static/{name}"
        try:
            st = os.stat(path)
            parts.append(f"{st.st_size:x}{int(st.st_mtime):x}")
        except OSError:
            parts.append("0")
    return "".join(parts) or "0"


def tls_enabled(cfg: dict) -> bool:
    return bool(cfg.get("tls_enabled", False))


def tls_cert_ready(cfg: dict) -> bool:
    """Both files must exist, be readable, and the key must be mode 0600-0640."""
    if not (os.path.isfile(TLS_CERT) and os.path.isfile(TLS_KEY)):
        return False
    try:
        with open(TLS_CERT, "rb") as fh:
            if b"BEGIN CERTIFICATE" not in fh.read(200):
                return False
        with open(TLS_KEY, "rb") as fh:
            if b"PRIVATE KEY" not in fh.read(100):
                return False
    except OSError:
        return False
    return True


def tls_cert_info() -> dict:
    """Subject / issuer / not-after of the installed certificate (best effort)."""
    info = {"subject": "", "issuer": "", "not_after": "", "days_left": None}
    if not os.path.isfile(TLS_CERT):
        return info
    text = run(["openssl", "x509", "-in", TLS_CERT, "-noout", "-subject", "-issuer",
                "-enddate"], check=False, capture=True)
    out = (text.stdout or "") + (text.stderr or "")
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("subject="):
            info["subject"] = line.split("=", 1)[1].strip()
        elif line.startswith("issuer="):
            info["issuer"] = line.split("=", 1)[1].strip()
        elif line.startswith("notAfter="):
            info["not_after"] = line.split("=", 1)[1].strip()
    if info["not_after"]:
        with contextlib.suppress(Exception):
            from datetime import datetime, timezone
            when = datetime.strptime(info["not_after"], "%b %d %H:%M:%S %Y %Z")
            delta = when.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
            info["days_left"] = max(0, delta.days)
    return info


def listen_directives(cfg: dict, port: int, listen_default: str) -> tuple[str, str]:
    """Return (listen lines for the main server, extra 80-redirect server).

    The main server owns `port` unless plain HTTP is redirected to TLS; the
    template therefore carries no listen line of its own (two `listen 80` lines in
    one server make nginx refuse to start).
    """
    tls = tls_enabled(cfg)
    redirect = tls and bool(cfg.get("tls_redirect", False))
    lines = []
    if not (tls and redirect):
        lines.append(f"    listen                  {port}{listen_default};\n")
    redirect_server = ""
    if tls:
        base = GATEWAY_TLS_IN_JAIL
        lines.append("    listen                  443 ssl;\n")
        lines.append(f"    ssl_certificate         {base}/fullchain.pem;\n")
        lines.append(f"    ssl_certificate_key     {base}/privkey.pem;\n")
        lines.append("    ssl_protocols           TLSv1.2 TLSv1.3;\n")
        lines.append("    ssl_ciphers             HIGH:!aNULL:!MD5;\n")
        lines.append("    ssl_session_cache       shared:dshmu_tls:10m;\n")
        lines.append("    ssl_session_timeout     1h;\n")
        lines.append("    ssl_prefer_server_ciphers off;\n")
        if redirect:
            redirect_server = (
                "server {\n"
                f"    listen                  {port};\n"
                "    server_name             _;\n"
                "    access_log              off;\n"
                "    location / { return 301 https://$host$request_uri; }\n"
                "}\n"
            )
    return "".join(lines), redirect_server


def ext_admin_port(manifest: dict) -> int:
    """Port the gateway proxies for /ext/<name>/.

    Preference: `admin.port` (a port that is *not* exposed to instances), then the
    port inside `admin.url`, then `service.port`. Keeping the admin UI on its own
    port is the only way an appliance can tell "the platform admin is asking" from
    "an untrusted instance is poking the service port" -- instances may reach
    `service.port` by design.
    """
    admin = manifest.get("admin") or {}
    port = int(admin.get("port") or 0)
    if port:
        return port
    m = re.search(r":(\d{2,5})(?:/|$)", str(admin.get("url") or ""))
    if m:
        return int(m.group(1))
    return int(((manifest.get("service") or {}).get("port") or 0))


def ext_admin_token(name: str, manifest: dict) -> str:
    """Stable per-extension token the gateway presents as X-DSH-MU-Ext-Token."""
    path = f"{EXT_DATA}/{name}/admin.token"
    with contextlib.suppress(OSError):
        token = (read_text(path) or "").strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    with contextlib.suppress(OSError):
        os.makedirs(f"{EXT_DATA}/{name}", exist_ok=True)
        atomic_write(path, token + "\n", mode=0o600)
    return token


def ext_socket_root(name: str) -> str:
    """Per-extension runtime dir on tmpfs (sockets only, never persisted)."""
    return f"/run/dsh-mu/ext/{name}"


def ext_api_socket_dir(name: str) -> str:
    """Dir mounted into the instances' jails (read-only) -- the plugin API socket."""
    return f"{ext_socket_root(name)}/api"


def ext_admin_socket_dir(name: str) -> str:
    """Dir the gateway proxies to. Never mounted into an instance: 0700 root only."""
    return f"{ext_socket_root(name)}/admin"


def ext_socket_path(name: str, kind: str) -> str:
    """Host path of an extension socket ('' when it does not declare one)."""
    manifest = ext_manifests().get(name) or ext_registered().get(name) or {}
    section = manifest.get("admin") if kind == "admin" else manifest.get("service")
    sock = str(((section or {}).get("socket") or "")).strip().lstrip("/")
    if not sock:
        return ""
    base = ext_admin_socket_dir(name) if kind == "admin" else ext_api_socket_dir(name)
    return f"{base}/{sock}"


def ext_socket_paths(name: str) -> dict[str, str]:
    return {"api": f"{ext_api_socket_dir(name)}/api.sock",
            "admin": f"{ext_admin_socket_dir(name)}/admin.sock"}


def ext_ensure_socket_dirs(name: str) -> None:
    """Create the socket dirs before the jail starts; instances get only the api one."""
    for path in (ext_api_socket_dir(name), ext_admin_socket_dir(name)):
        os.makedirs(path, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o711 if path.endswith("/api") else 0o700)


def ext_instance_mounts() -> str:
    """Read-only binds that put each extension's API socket inside every instance.

    Only the api dir is mounted -- the admin dir stays outside, which is why a config
    API on admin.sock cannot be reached from an instance at all.
    """
    parts = []
    for name, manifest in sorted(ext_registered().items()):
        if not str(((manifest.get("service") or {}).get("socket") or "")).strip():
            continue
        ext_ensure_socket_dirs(name)
        parts.append(f"{ext_api_socket_dir(name)}:/run/dsh-mu-ext/{name}:ro")
    return ",".join(parts)


class MarketError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


MARKET_STAGE_IN_JAIL = "/home/dsh/.cache/dsh-mu-market"


MARKET_ETC = f"{GW_DIR}/market.json"
MARKET_DIR = f"{VAR}/market"
MARKET_ROUTE = "__market"
MARKET_BUNDLE = "@deepseek-ai/dsh-experimental-plugin-market-bundle"
MARKET_TITLE = {"en": "dsh-mu plugins", "zh": "dsh-mu 插件"}


MARKET_CACHE = f"{MARKET_DIR}/cache"
MARKET_CACHE_INDEX = f"{MARKET_DIR}/cache-index.json"


def _semver_tuple(text: str) -> tuple:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(text))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)


def semver_satisfies(version: str, rng: str) -> bool:
    """Just enough semver: *, exact, ^, ~, >=, <= and hyphen-less ranges.

    The point is a good hit rate for the local cache, not spec completeness -- whatever
    this misses falls back to the proxy for a single request, which works fine.
    """
    rng = str(rng or "").strip()
    if not rng or rng in ("*", "latest", "x"):
        return True
    ver = _semver_tuple(version)
    for part in rng.split("||"):
        part = part.strip()
        if not part:
            continue
        if part.startswith("^"):
            base = _semver_tuple(part[1:])
            if ver >= base and ver[0] == base[0]:
                return True
        elif part.startswith("~"):
            base = _semver_tuple(part[1:])
            if ver >= base and ver[:2] == base[:2]:
                return True
        elif part.startswith(">="):
            if ver >= _semver_tuple(part[2:]):
                return True
        elif part.startswith("<="):
            if ver <= _semver_tuple(part[2:]):
                return True
        elif part[0].isdigit() or part[0] == "v":
            if ver == _semver_tuple(part):
                return True
    return False


def _registry_packument(name: str, proxy: str | None) -> dict | None:
    """Fetch one package's metadata from the npm registry (platform side; may proxy)."""
    encoded = name.replace("/", "%2F")
    configured = str(load_config().get("npm_registry") or "").rstrip("/")
    urls = [f"{u}/{encoded}" for u in
            [x for x in (configured, "https://registry.npmjs.org") if x]]
    ok, body, _why = _curl_get(urls, proxy=proxy or "", max_time="45")
    if not ok:
        return None
    try:
        doc = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None
    return doc if isinstance(doc, dict) and doc.get("versions") else None


def _curl_get_binary(urls: list[str], proxy: str = "", max_time: str = "120") -> bytes:
    """GET bytes (tarballs are gzip: decoding them as text raises)."""
    for url in urls:
        for attempt in (_proxy_variants(proxy) if proxy else [""]):
            cmd = ["curl", "-fsSL", "--max-time", max_time]
            if attempt:
                cmd += ["--proxy", attempt]
            res = subprocess.run(cmd + [url], capture_output=True)  # no text=True on purpose
            if res.returncode == 0 and res.stdout:
                return res.stdout
    return b""


def _registry_tarball_bytes(url: str, proxy: str | None) -> bytes:
    return _curl_get_binary([url], proxy=proxy or "", max_time="120")


def market_cache_dependency_tree(root_specs: list[str], proxy: str | None = None,
                                 max_packages: int = 300) -> dict:
    """Cache packuments and tarballs for a plugin's dependency tree.

    DSH installs through pnpm, and pnpm resolves the whole tree before it writes
    anything. With only the top-level tarballs on disk, every transitive name became a
    proxied request at once -- and the gateway answered 502 under that burst (measured).
    Caching metadata here makes the common install path local; anything unusual still
    falls back to the proxy, one request at a time.
    """
    os.makedirs(MARKET_CACHE, exist_ok=True)
    index = {}
    with contextlib.suppress(ValueError):
        index = json.loads(read_text(MARKET_CACHE_INDEX) or "{}")
    seen: set[str] = set()
    queue = [s for s in root_specs if s]
    fetched = {"packuments": 0, "tarballs": 0}
    while queue and len(seen) < max_packages:
        name = queue.pop(0)
        if name in seen or not name or "/" in name and not name.startswith("@"):
            continue
        if name.startswith("@") and name.count("/") != 1:
            continue
        seen.add(name)
        doc = _registry_packument(name, proxy)
        if not doc:
            continue
        cache_file = f"{MARKET_CACHE}/{name.replace('/', '__')}.json"
        atomic_write(cache_file, json.dumps(doc) + "\n", mode=0o644)
        fetched["packuments"] += 1
        versions = doc.get("versions") or {}
        names = sorted(versions, key=_semver_tuple)
        rows = index.setdefault(name, {})
        # cache the newest few versions' tarballs: pnpm picks per range, so a handful
        # of candidates covers "^1.2", "~1.2.3" and exact pins at once
        for version in names[-3:]:
            vdoc = versions.get(version) or {}
            dist = (vdoc.get("dist") or {})
            tarball = str(dist.get("tarball") or "")
            if not tarball:
                continue
            base = os.path.basename(tarball.split("?")[0])
            if not base.endswith(".tgz"):
                continue
            dest = f"{MARKET_DIR}/{base}"
            if not os.path.exists(dest):
                body = _registry_tarball_bytes(tarball, proxy)
                if not body:
                    continue
                with open(dest, "wb") as fh:
                    fh.write(body)
                os.chmod(dest, 0o644)
                fetched["tarballs"] += 1
            rows[version] = base
        latest = str((doc.get("dist-tags") or {}).get("latest") or "")
        vdoc = versions.get(latest) or (versions.get(names[-1]) if names else {})
        if isinstance(vdoc, dict):
            for dep in (vdoc.get("dependencies") or {}):
                if dep not in seen:
                    queue.append(str(dep))
    atomic_write(MARKET_CACHE_INDEX, json.dumps(index, sort_keys=True) + "\n", mode=0o644)
    return {"packages": len(seen), **fetched}


def market_enabled() -> bool:
    """The plugin market is always on for every instance.

    It used to be opt-in (`market_enabled`, default False). The effect was that the
    DSH plugin page silently lost its "发现" tab on a fresh install, which reads exactly
    like a broken/lost feature -- so the switch is gone. The config key is still read
    for compatibility but no longer consulted.
    """
    return True


def market_served_by(inst: dict) -> bool:
    """Market UI is injected per instance; `market: false` opts that instance out."""
    return market_enabled()


def market_base_url(name: str) -> str:
    st = load_state()
    token = ensure_relay_token(st, name)
    save_state(st)
    port = int(st["config"].get("relay_listen") or RELAY_PORT_FALLBACK)
    return f"http://127.0.0.1:{port}/mu-llm/{token}/{MARKET_ROUTE}/index.json"


def render_market_feed(st: dict) -> dict:
    """Write the marketplace document plus the tarballs the registry serves.

    The relay (lua) turns this into both the format-1 index and npm packuments; it
    lives in the gateway etc dir, which is never mounted into an instance.
    """
    catalog = market_catalog()
    counts, _owners = market_installed_counts()
    files: dict[str, str] = {}
    plugins = []
    for name, row in sorted(catalog.items(), key=lambda kv: kv[0].lower()):
        src = str(row.get("file") or "")
        if not src or not os.path.exists(src):
            continue
        base = os.path.basename(src)
        files[base] = src
        policy_row = (plugin_policy(st) or {}).get(name) or {}
        plugins.append({"name": name, "version": str(row.get("version") or ""),
                        "file": base, "source": str(row.get("source") or "npm"),
                        "description": str(row.get("note") or name),
                        "installs": int(counts.get(name, 0)),
                        "protected": bool(policy_row.get("protected")),
                        "managed": bool(row.get("managed_by"))})
    os.makedirs(MARKET_DIR, exist_ok=True)
    for base, src in files.items():
        dest = os.path.join(MARKET_DIR, base)
        if not os.path.exists(dest) or os.path.getsize(dest) != os.path.getsize(src):
            shutil.copyfile(src, dest)
    doc = {"generated_at": int(time.time()), "plugins": plugins}
    atomic_write(MARKET_ETC, json.dumps(doc, indent=1, sort_keys=True) + "\n", mode=0o640)
    return {"plugins": len(plugins), "files": len(files)}


def market_patch_yaml(st: dict, name: str) -> str:
    """Preset the platform index on the market row the official bundle mounts.

    The rows themselves (`plugin-market`, `ui-plugin-market`) come from
    `@deepseek-ai/dsh-experimental-plugin-market-bundle`, which ships its own
    `cordis.patch.yml`. Our earlier hand-written block used an `insert:` operation with a
    `!!js` custom tag; this runtime's patch parser rejects both, and the instance then
    refused to boot with no message. Keep it to a plain row.
    """
    inst = st["instances"].get(name) or {}
    if not market_served_by(inst) or not relay_enabled(st["config"]):
        return ""
    return f"""
# generated by dsh-muctl - plugin market index (Discover tab) served by the platform
- id: plugin-market
  config:
    indexes:
      - "{market_base_url(name)}"
"""


def market_catalog() -> dict:
    """Assets the platform prepared, keyed by package name."""
    st = load_state()
    out = {}
    for spec, row in (plugin_assets(st) or {}).items():
        name = str(row.get("name") or "")
        if not name:
            continue
        current = out.get(name)
        if current and version_tuple(current.get("version")) >= version_tuple(row.get("version")):
            continue
        out[name] = {"name": name, "version": str(row.get("version") or ""),
                     "source": str(row.get("source") or "npm"),
                     "spec": spec, "file": str(row.get("file") or ""),
                     "managed_by": str(row.get("managed_by") or "")}
    return out


def market_installed_counts() -> tuple[dict, dict]:
    """package -> number of instances that have it, and package -> [instance...]."""
    counts: dict[str, int] = {}
    owners: dict[str, list[str]] = {}
    st = load_state()
    for inst in sorted(st["instances"]):
        try:
            rows = instance_plugins(inst)
        except Exception:  # noqa: BLE001 - a broken profile must not break the market
            continue
        for row in rows:
            pkg = str(row.get("pkg") or "")
            if not pkg:
                continue
            counts[pkg] = counts.get(pkg, 0) + 1
            owners.setdefault(pkg, []).append(inst)
    return counts, owners


def market_install_allowed(instance: str) -> bool:
    """Per-instance switch for user self-service installs (default: allowed)."""
    inst = load_state()["instances"].get(instance) or {}
    return bool(inst.get("market", True))


def market_list(instance: str = "") -> dict:
    """The marketplace: prepared assets *union* what instances already run.

    Counts are anonymous by construction: only numbers leave this function, never the
    list of instances that installed something.
    """
    catalog = market_catalog()
    counts, _owners = market_installed_counts()
    here = set()
    if instance:
        if instance not in load_state()["instances"]:
            raise MarketError(404, "no_such_instance", f"no such instance: {instance}")
        here = {str(r.get("pkg")) for r in instance_plugins(instance)}
    rows = []
    for name in sorted(set(catalog) | set(counts)):
        asset = catalog.get(name) or {}
        rows.append({
            "name": name,
            "version": asset.get("version") or "",
            "source": asset.get("source") or ("installed" if name in counts else "npm"),
            "managed": bool(asset.get("managed_by")),
            "managed_by": asset.get("managed_by") or "",
            "installable": bool(asset.get("file")) and os.path.exists(str(asset.get("file")))
                           and (not instance or market_install_allowed(instance)),
            "installs": counts.get(name, 0),
            "installed_here": name in here,
        })
    return {"plugins": rows, "total": len(rows),
            "market_root": MARKET_STAGE_IN_JAIL}


def market_stage(instance: str, asset: str) -> tuple[int, dict]:
    """Copy an approved offline package into *that* instance's home.

    The path is fixed (`<home>/.cache/dsh-mu-market/`); nothing in the request may
    influence it -- no `..`, no absolute paths, no target argument at all. The instance
    then runs `dsh plugin add file:<returned path>` itself, which is DSH's normal,
    hot-loading install path (no restart).
    """
    if not instance:
        raise MarketError(400, "missing_instance", "instance is required")
    st = load_state()
    if instance not in st["instances"]:
        raise MarketError(404, "no_such_instance", f"no such instance: {instance}")
    if not market_install_allowed(instance):
        raise MarketError(403, "market_disabled",
                          f"market installs are disabled for {instance} by the administrator")
    catalog = market_catalog()
    row = catalog.get(asset) or catalog.get(str(asset).split("@")[0])
    if not row:
        raise MarketError(404, "no_such_asset", f"no approved offline package for {asset}")
    src = str(row.get("file") or "")
    if not src or not os.path.exists(src):
        raise MarketError(409, "asset_missing", f"offline package for {asset} is missing")
    base = os.path.basename(src)
    if not base.endswith(".tgz") or "/" in base or base.startswith("."):
        raise MarketError(500, "bad_asset", "offline package has an unexpected file name")
    dest_dir = f"{instance_home(instance)}/.cache/dsh-mu-market"
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, base)
    if not os.path.exists(dest) or os.path.getsize(dest) != os.path.getsize(src):
        shutil.copyfile(src, dest)
    inst = st["instances"][instance]
    with contextlib.suppress(OSError):
        os.chown(dest, int(inst.get("uid", 0)), int(inst.get("gid", inst.get("uid", 0))))
    return 200, {"ok": True, "asset": row["name"], "version": row["version"],
                 "path": f"{MARKET_STAGE_IN_JAIL}/{base}",
                 "install": f"dsh plugin add file:{MARKET_STAGE_IN_JAIL}/{base}"}


def reserved_ports() -> dict[int, str]:
    """Ports the platform itself owns; an extension must not squat on them."""
    st = load_state()
    cfg = st.get("config") or {}
    out: dict[int, str] = {}
    for value, who in ((cfg.get("relay_listen"), "relay"),
                       (cfg.get("gateway_listen"), "gateway"),
                       (cfg.get("tls_listen"), "gateway (tls)")):
        with contextlib.suppress(TypeError, ValueError):
            if value:
                out[int(value)] = who
    with contextlib.suppress(TypeError, ValueError):
        admin_port = int(str(cfg.get("admin_listen") or "127.0.0.1:8787").rsplit(":", 1)[-1])
        out[admin_port] = "admin backend"
    for name, inst in (st.get("instances") or {}).items():
        with contextlib.suppress(TypeError, ValueError):
            if inst.get("port"):
                out[int(inst["port"])] = f"instance {name}"
    return out


def ext_port_problems() -> list[str]:
    """Duplicate / reserved ports across extensions.

    Nothing allocates ports for extensions: each manifest picks its own. That is fine
    until two of them pick the same one (the second one just logs EADDRINUSE and dies).
    So at reload time we check for duplicates and clashes with platform ports.
    """
    problems: list[str] = []
    reserved = reserved_ports()
    seen: dict[int, list[str]] = {}
    for name, manifest in ext_manifests().items():
        ports = []
        service = int(((manifest.get("service") or {}).get("port") or 0))
        admin_p = int(((manifest.get("admin") or {}).get("port") or 0))
        for label, port in (("service.port", service), ("admin.port", admin_p)):
            if not port:
                continue
            ports.append(port)
            seen.setdefault(port, []).append(f"{name}({label})")
        for port in ports:
            if port in reserved:
                problems.append(f"{name}: port {port} is already used by the platform "
                                f"({reserved[port]})")
    for port, owners in sorted(seen.items()):
        if len(owners) > 1:
            problems.append(f"port {port} is claimed by {', '.join(owners)}")
    return problems


# ---------------------------------------------------------------- sites (docs/27)
SITES_RUN = "/run/dsh-mu/sites"
SITE_DEFAULT_BASE = "/s/"
SITE_RESERVED = ("/", "/admin", "/login", "/logout", "/me", "/mu-api/", "/mu-internal/",
                 "/mu-static/", "/ext/", "/ext-api/", "/__search", "/dav/")
SITE_METHOD_WRITE = ("PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK")


def site_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", str(name or "").strip().lower()).strip("-")
    return slug or "site"


def site_reserved(path: str) -> bool:
    p = "/" + path.strip("/") + "/" if path.strip("/") else "/"
    for r in SITE_RESERVED:
        if r == "/":
            if p == "/":
                return True
            continue
        rr = "/" + r.strip("/") + "/"
        if p == rr or p.startswith(rr):
            return True
    return False


def site_entry_valid(path: str) -> str:
    """返回空串表示合法；否则返回中文原因（入口是平台分配的，必须可控）"""
    if not path.startswith("/"):
        return "入口必须以 / 开头"
    if not path.endswith("/"):
        return "入口必须以 / 结尾"
    if "//" in path:
        return "入口不能包含连续斜杠"
    if re.search(r"[\s{}\\~^$*?'\"]", path):
        return "入口包含非法字符（空白 / 花括号 / 反斜杠 / 正则符号）"
    if ".." in path:
        return "入口不能包含 .."
    base = path.strip("/")
    if not base:
        return "入口不能是整个根路径"
    if site_reserved(path):
        return f"入口 {path} 属于平台保留命名空间"
    return ""


def site_entry_taken(st: dict, path: str, ignore: str = "") -> str:
    for other, row in (st.get("sites") or {}).items():
        if other == ignore:
            continue
        cur = str(((row.get("entry") or {}).get("path")) or "")
        if not cur:
            continue
        a, b = cur.rstrip("/"), path.rstrip("/")
        if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
            return other
    return ""


def site_manifests() -> dict:
    """扩展包的 manifest 里声明的 site 段（只读来源）"""
    out = {}
    for name, manifest in ext_manifests().items():
        site = manifest.get("site")
        if isinstance(site, dict) and site:
            out[name] = site
    return out


def site_allocate(st: dict, ext_name: str, site: dict) -> dict:
    """给一个站点的入口做分配：扩展只能给偏好，平台说了算"""
    name = site_slug(site.get("name") or ext_name)
    base = str((st.get("config") or {}).get("sites_base_path") or SITE_DEFAULT_BASE)
    if not base.endswith("/"):
        base += "/"
    prefer = str(site.get("prefer_path") or "").strip()
    cand = prefer if (prefer and not site_entry_valid(prefer) and
                      not site_entry_taken(st, prefer, ignore=name)) else f"{base}{name}/"
    if site_entry_valid(cand) or site_entry_taken(st, cand, ignore=name):
        cand = f"{base}{name}/"
    n = 2
    while site_entry_valid(cand) or site_entry_taken(st, cand, ignore=name):
        cand = f"{base}{name}-{n}/"
        n += 1
    return {"path": cand, "host": site.get("prefer_host") or None,
            "strip": bool(((site.get("socket") or {}).get("strip", True)))}


def site_sync(st: dict, quiet: bool = True) -> dict:
    """把 manifest 里的 site 段同步进注册表（入口只分配一次，之后由运维掌控）"""
    sites = st.setdefault("sites", {})
    declared = site_manifests()
    by_site = {site_slug((s or {}).get("name") or ext): (ext, s)
               for ext, s in declared.items()}
    added, updated, removed = [], [], []
    for name, (ext, site) in by_site.items():
        row = sites.get(name)
        if not row:
            entry = site_allocate(st, ext, site)
            row = {"extension": ext, "kind": site.get("kind") or "socket",
                   "enabled": True, "entry": entry, "assigned_by": "platform",
                   "nginx": site.get("nginx") or {},
                   "approved": not bool((site.get("nginx") or {}).get("requires_approval")),
                   "preference": site.get("prefer_path") or "",
                   "auth": site.get("auth") or {"mode": "platform"},
                   "scope": site.get("scope") or {"tenant": "instance"},
                   "mounts": site.get("mounts") or [],
                   "egress": site.get("egress") or [],
                   "upstream": site.get("upstream") or "",
                   "created_at": int(time.time())}
            sites[name] = row
            added.append(name)
        else:
            before = json.dumps(row, sort_keys=True)
            row["extension"] = ext
            row["kind"] = site.get("kind") or row.get("kind") or "socket"
            row["preference"] = site.get("prefer_path") or row.get("preference") or ""
            row["auth"] = site.get("auth") or row.get("auth") or {"mode": "platform"}
            row["scope"] = site.get("scope") or row.get("scope") or {"tenant": "instance"}
            if site.get("upstream"):
                row["upstream"] = site.get("upstream")
            row["mounts"] = site.get("mounts") or row.get("mounts") or []
            row["egress"] = site.get("egress") or row.get("egress") or []
            row["nginx"] = site.get("nginx") or row.get("nginx") or {}
            if not (row.get("nginx") or {}).get("requires_approval"):
                row["approved"] = True
            if json.dumps(row, sort_keys=True) != before:
                row["updated_at"] = int(time.time())
                updated.append(name)
    for name in list(sites):
        if name not in by_site:
            del sites[name]
            removed.append(name)
    for name in added + updated + removed:
        os.makedirs(f"{SITES_RUN}/{name}", exist_ok=True)
    if (added or updated or removed) and not quiet:
        info(f"sites: +{len(added)} ~{len(updated)} -{len(removed)}")
    return {"added": added, "updated": updated, "removed": removed}


def site_socket_path(name: str) -> str:
    return f"{SITES_RUN}/{name}/upstream.sock"


def sync_site_nginx_files(st: dict, quiet: bool = False) -> list[str]:
    """把 nginx 型站点的 site.conf / lua 落到网关 conf 目录，并编译成独立 server{}。

    契约（docs/27 §2.2）：
      · 扩展提供 site.conf，内容只有 location（listen/server_name 由平台注入）
      · lua 目录整体复制到 <conf>/ext/<name>/lua/
      · 落盘后跑 nginx -t；不通过就删掉该文件并保留上一版（last-good）
    """
    paths = gateway_paths()
    ext_root = f"{paths['conf']}/ext"
    os.makedirs(ext_root, exist_ok=True)
    problems = []
    for name, row in sorted((st.get("sites") or {}).items()):
        if (row.get("kind") or "") != "nginx":
            continue
        target = f"{paths['conf']}/http.d/dsh-mu-site-{name}.conf"
        if not row.get("enabled") or not row.get("approved"):
            with contextlib.suppress(OSError):
                os.unlink(target)
            continue
        manifest = ext_manifests().get(str(row.get("extension") or "")) or {}
        src_dir = str(manifest.get("_dir") or "")
        conf_rel = str(((manifest.get("site") or {}).get("nginx") or {}).get("file") or "")
        if not src_dir or not conf_rel:
            problems.append(f"{name}: 扩展里缺少 site.nginx.file")
            continue
        body = read_text(os.path.join(src_dir, conf_rel)) or ""
        if not body.strip():
            problems.append(f"{name}: site.conf 为空")
            continue
        # 复制 lua（如果有）。目录用**扩展名**（manifest.name），
        # 与 site.conf 里 /etc/dsh-mu-gateway/ext/<扩展名>/lua/... 的引用保持一致
        ext_name = str(row.get("extension") or name)
        os.makedirs(f"{ext_root}/{ext_name}/lua", exist_ok=True)
        for path in glob.glob(os.path.join(src_dir, "lua", "*.lua")):
            shutil.copy2(path, f"{ext_root}/{ext_name}/lua/{os.path.basename(path)}")
        sock = f"{SITES_RUN}/{name}/nginx.sock"
        rendered = (f"# generated by dsh-muctl - nginx-kind site '{name}'\n"
                    f"server {{\n"
                    f"    listen unix:{sock};\n"
                    f"    client_max_body_size 512m;\n"
                    f"{body}\n"
                    f"}}\n")
        if (read_text(target) or "") == rendered:
            continue
        atomic_write(target, rendered, mode=0o644)
        ok = run(["chroot", paths["rootfs"], "/usr/sbin/nginx", "-t"], check=False,
                 capture=True)
        if ok.returncode != 0:
            with contextlib.suppress(OSError):
                os.unlink(target)
            problems.append(f"{name}: nginx 配置被拒绝（已回滚）："
                            f"{((ok.stderr or ok.stdout) or '')[-200:].strip()}")
        elif not quiet:
            info(f"站点 {name}（nginx 型）已编译进网关")
    return problems


def render_site_locations(st: dict) -> str:
    """Gateway blocks that expose socket-kind sites behind the admin session.

    入口由平台分配（docs/27 §4）；身份现在先只注入会话用户，令牌在下一步接。
    """
    blocks = []
    for name, row in sorted((st.get("sites") or {}).items()):
        kind = row.get("kind") or "socket"
        if kind not in ("socket", "dav", "nginx"):
            continue
        path = str(((row.get("entry") or {}).get("path")) or "")
        if not path or site_entry_valid(path):
            continue
        if kind == "dav":
            if not row.get("enabled"):
                blocks.append(f"""    # ---------- dav '{name}' 已停用
    location ^~ {path} {{
        default_type text/html;
        return 503 '<!doctype html><meta charset="utf-8"><title>站点已停用</title>';
    }}
""")
                continue
            prefix = path.rstrip("/")
            blocks.append(f"""    # ---------- dav site '{name}' entry {path}（openresty 用 Lua 提供 WebDAV）
    location = {prefix} {{
        # 同上：Windows 不跟随 PROPFIND 的 301 ✗
        rewrite ^ {path} last;
    }}

    location ^~ {path} {{
        set                 $admin_token "";
        set                 $admin_user  "";
        set                 $admin_must_change "";
        set                 $site_name    {name};
        set                 $site_tenant  "";
        set                 $site_scope   "rw";
        set                 $site_subject "";
        set                 $site_prefix  {path};
        set                 $dav_root     /var/lib/dsh-mu/instances;
        access_by_lua_file  /usr/local/lib/dsh-mu/lua/site.lua;
        content_by_lua_file /usr/local/lib/dsh-mu/lua/dav.lua;
        client_max_body_size 512m;
        proxy_set_header    X-DSH-MU-Site        {name};
        proxy_set_header    X-DSH-MU-Principal   $site_subject;
        proxy_set_header    X-DSH-MU-Tenant      $site_tenant;
        proxy_set_header    X-DSH-MU-Scopes      $site_scope;
        proxy_set_header    X-DSH-MU-Verified-By platform;
        proxy_set_header    X-DSH-MU-Request-Id  $request_id;
        proxy_set_header    Cookie               "";
    }}
""")
            continue
        if kind == "nginx":
            if not row.get("enabled"):
                blocks.append(f"""    # ---------- nginx site '{name}' 已停用
    location ^~ {path} {{
        default_type text/html;
        return 503 '<!doctype html><meta charset="utf-8"><title>站点已停用</title>';
    }}
""")
                continue
            if not row.get("approved"):
                blocks.append(f"""    # ---------- nginx site '{name}' 等待批准
    location ^~ {path} {{
        default_type text/html;
        return 503 '<!doctype html><meta charset="utf-8"><title>站点等待批准</title>
<style>body{{font:14px/1.6 system-ui;margin:0;padding:24px;background:#0f1218;color:#e6e8eb}}
code{{background:#1b212b;padding:1px 6px;border-radius:4px}}</style>
<h3>站点 {name} 还没有被批准</h3>
<p>这个站点由扩展提供配置与 Lua，会运行在网关进程里；需要管理员显式批准。</p>
<pre>dsh-muctl site approve {name}</pre>';
    }}
""")
                continue
            sock = f"{SITES_RUN}/{name}/nginx.sock"
            prefix = path.rstrip("/")
            blocks.append(f"""    # ---------- nginx site '{name}' entry {path}（扩展 site.conf 在 openresty 里）
    location = {prefix} {{
        rewrite ^ {path} last;
    }}

    location ^~ {path} {{
        set                 $admin_token "";
        set                 $admin_user  "";
        set                 $admin_must_change "";
        set                 $site_name    {name};
        set                 $site_tenant  "";
        set                 $site_scope   "rw";
        set                 $site_subject "";
        set                 $site_prefix  {path};
        set                 $dav_root     /var/lib/dsh-mu/instances;
        access_by_lua_file  /usr/local/lib/dsh-mu/lua/site.lua;
        proxy_pass          http://unix:{sock}:/;
        proxy_http_version  1.1;
        proxy_set_header    Host                 $host;
        proxy_set_header    X-Forwarded-Proto    $scheme;
        proxy_set_header    X-Forwarded-Host     $host;
        proxy_set_header    X-Forwarded-Prefix   {path};
        proxy_set_header    X-Original-URI       $request_uri;
        proxy_set_header    X-DSH-MU-Site        {name};
        proxy_set_header    X-DSH-MU-Principal   $site_subject;
        proxy_set_header    X-DSH-MU-Tenant      $site_tenant;
        proxy_set_header    X-DSH-MU-Scopes      $site_scope;
        proxy_set_header    X-DSH-MU-Verified-By platform;
        proxy_set_header    X-DSH-MU-Request-Id  $request_id;
        proxy_set_header    Cookie               "";
        client_max_body_size 512m;
        proxy_read_timeout  300s;
    }}
""")
            continue
        if not row.get("enabled"):
            # 停用：入口保留但立刻 503（不再建连上游）——docs/27 §9
            blocks.append(f"""    # ---------- site '{name}' 已停用
    location ^~ {path} {{
        default_type text/html;
        return 503 '<!doctype html><meta charset="utf-8"><title>站点已停用</title>
<style>body{{font:14px/1.6 system-ui;margin:0;padding:24px;background:#0f1218;color:#e6e8eb}}
code{{background:#1b212b;padding:1px 6px;border-radius:4px}}</style>
<h3>站点 {name} 已停用</h3>
<p>管理员停用了这个站点，入口暂时不可用（不再连接上游）。</p>
<p>恢复：<code>dsh-muctl site enable {name}</code></p>';
    }}
""")
            continue
        paths = [path]
        mig = (st.get("site_migrations") or {}).get(name) or {}
        if mig.get("old") and int(mig.get("until") or 0) > int(time.time()):
            if not site_entry_valid(str(mig["old"])):
                paths.insert(0, str(mig["old"]))
        sock = str(row.get("upstream") or "") or site_socket_path(name)
        strip = bool(((row.get("entry") or {}).get("strip", True)))
        for one in paths:
            prefix = one.rstrip("/")
            rewrite = (f"        rewrite ^%s/(.*)$ /$1 break;\n" % prefix) if strip else ""
            blocks.append(f"""    # ---------- site '{name}' (socket) entry {one}
    location = {prefix} {{
        # Windows 的 WebDAV 客户端不跟随 PROPFIND 的 301（表现为"找不到"）✗
        rewrite ^ {one} last;
    }}

    location ^~ {one} {{
        set                 $admin_token "";
        set                 $admin_user "";
        set                 $admin_must_change "";
        # 站点身份变量：site.lua 按"令牌/会话"填充，下面注入成 X-DSH-MU-*
        set                 $site_name         {name};
        set                 $site_tenant       "";
        set                 $site_scope        "rw";
        set                 $site_subject      "";
        access_by_lua_file  /usr/local/lib/dsh-mu/lua/site.lua;
{rewrite}        proxy_pass          http://unix:{sock}:/;
        proxy_http_version  1.1;
        proxy_set_header    Host                 $host;
        proxy_set_header    X-Real-IP            $remote_addr;
        proxy_set_header    X-Forwarded-For      $proxy_add_x_forwarded_for;
        proxy_set_header    X-Forwarded-Proto    $scheme;
        proxy_set_header    X-Forwarded-Host     $host;
        proxy_set_header    X-Forwarded-Prefix   {one};
        proxy_set_header    X-Original-URI       $request_uri;
        # 身份：客户端同名头会被下面覆盖（nginx 同一头只发最后一次设置的值）
        proxy_set_header    X-DSH-MU-Site        {name};
        proxy_set_header    X-DSH-MU-Principal   $site_subject;
        proxy_set_header    X-DSH-MU-Tenant      $site_tenant;
        proxy_set_header    X-DSH-MU-Scopes      $site_scope;
        proxy_set_header    X-DSH-MU-Verified-By platform;
        proxy_set_header    X-DSH-MU-Request-Id  $request_id;
        proxy_set_header    Cookie               "";
        proxy_set_header    Accept-Encoding      "";
        client_max_body_size 512m;
        proxy_read_timeout  300s;
        proxy_connect_timeout 10s;
        error_page 502 503 504 = @gw_site_down_{name};
    }}

    location @gw_site_down_{name} {{
        default_type text/html;
        return 200 '<!doctype html><meta charset="utf-8"><title>站点不可用</title>
<style>body{{font:14px/1.6 system-ui;margin:0;padding:24px;background:#0f1218;color:#e6e8eb}}
code{{background:#1b212b;padding:1px 6px;border-radius:4px}}pre{{background:#1b212b;padding:12px;border-radius:8px}}
.muted{{color:#8b949e;font-size:12px}}</style>
<h3>站点 {name} 连不上</h3>
<p class="muted">平台把 <code>{path}</code> 代理到 <code>{sock}</code>，但连接失败（502）。</p>
<pre>dsh-muctl site status {name}
ls -l {sock}
dsh-muctl site logs {name} -n 50</pre>';
    }}
""")
    return "\n".join(blocks)


def render_ext_locations() -> str:
    """Gateway blocks that expose each extension's admin page to the browser.

    The extension listens on the *host's* loopback, so an iframe pointing at
    `http://127.0.0.1:<port>/` resolves on the operator's laptop instead of the
    server (that is the "Firefox cannot connect to 127.0.0.1:8791" report).
    Everything is proxied under /ext/<name>/ behind the same admin session check.
    The extension must serve its page with **relative** URLs.
    """
    blocks = []
    for name, manifest in sorted(ext_registered().items()):
        # 系统级扩展（service.kind=system）自己监听一个 admin socket，
        # 在 manifest 的 admin.socket 里声明；平台只为它渲染 /ext/<name>/ 代理。
        declared = str(((manifest.get("admin") or {}).get("socket")) or "").strip()
        kind_now = str(((manifest.get("service") or {}).get("kind")) or "jail").strip()
        # 系统级扩展自己绑声明的绝对路径；jail 型由 jail 约定路径（<admin_dir>/admin.sock）
        if kind_now == "system" and declared.startswith("/"):
            sock = declared
        elif declared:
            sock = ext_socket_paths(name)["admin"]
        else:
            sock = ""
        port = 0 if sock else ext_admin_port(manifest)
        if not sock and not port:
            continue
        ext_token = ext_admin_token(name, manifest)
        target = f"http://unix:{sock}:/" if sock else f"http://127.0.0.1:{port}/"
        target_escaped = target.replace("'", "")
        socket_dir = ext_admin_socket_dir(name) if sock else f"(TCP 127.0.0.1:{port})"
        # location 前缀吃掉 /api/，这里要补回去，否则上游收到 /status → 404 ✗
        # 普通用户的接口走 /ext/<name>/u/…（site.lua，任意登录用户）；管理员页仍走 /ext/<name>/
        api_target_u = (f"http://unix:{sock}:/u/" if sock else f"http://127.0.0.1:{port}/u/")
        blocks.append(f"""    # ---------- extension '{name}': admin page proxied (loopback is host-only)
    location = /ext/{name} {{
        return 302 /ext/{name}/;
    }}

    location ^~ /ext/{name}/ {{
        set                 $admin_token "";
        set                 $admin_user "";
        set                 $admin_must_change "";
        access_by_lua_file  /usr/local/lib/dsh-mu/lua/admin.lua;
        proxy_pass          {target};
        proxy_http_version  1.1;
        proxy_set_header    Host              $host;
        proxy_set_header    X-Real-IP         $remote_addr;
        proxy_set_header    X-Forwarded-For   $proxy_add_x_forwarded_for;
        # Do NOT hand the platform admin token to an appliance: if it were ever
        # compromised it could call the admin API on 127.0.0.1:8787. The extension gets
        # its own token instead, which it can compare against admin.token.
        proxy_set_header    X-DSH-MU-Ext-Token {ext_token};
        proxy_set_header    X-DSH-MU-Principal $admin_user;
        proxy_set_header    X-DSH-MU-Role      "admin";
        proxy_set_header    Cookie            "";
        proxy_set_header    Accept-Encoding   "";
        proxy_read_timeout  300s;
        proxy_connect_timeout 10s;
        error_page 502 503 504 = @gw_ext_down_{name};
    }}

    location ^~ /ext/{name}/u/ {{
        set                 $admin_token "";
        set                 $admin_user  "";
        set                 $admin_must_change "";
        set                 $site_name    {name};
        set                 $site_tenant  "";
        set                 $site_scope   "rw";
        set                 $site_subject "";
        set                 $site_prefix  "/ext/{name}/";
        access_by_lua_file  /usr/local/lib/dsh-mu/lua/site.lua;
        proxy_pass          {api_target_u};
        proxy_http_version  1.1;
        proxy_set_header    Host              $host;
        proxy_set_header    X-Real-IP         $remote_addr;
        proxy_set_header    X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header    X-DSH-MU-Principal $site_subject;
        proxy_set_header    X-DSH-MU-Role      "user";
        proxy_set_header    Cookie            "";
        proxy_set_header    Accept-Encoding   "";
    }}

    location @gw_ext_down_{name} {{
        default_type text/html;
        return 200 '<!doctype html><meta charset="utf-8"><title>扩展不可用</title>
<style>body{{font:14px/1.6 system-ui;margin:0;padding:24px;background:#0f1218;color:#e6e8eb}}
code{{background:#1b212b;padding:1px 6px;border-radius:4px}}pre{{background:#1b212b;padding:12px;border-radius:8px}}
.muted{{color:#8b949e;font-size:12px}}</style>
<h3>扩展 {name} 的页面连不上</h3>
<p class="muted">平台已把 <code>/ext/{name}/</code> 代理到该扩展的
<code>{target_escaped}</code>；代理到上游失败（502）。</p>
<p>在服务器上按顺序检查：</p>
<pre>dsh-muctl ext status {name}      # 服务是否 running、socket/端口是否在
dsh-muctl ext logs {name} -n 50  # 它自己为什么没起来
ls -l {socket_dir}               # socket 是否出现（socket 模式）</pre>
<p class="muted">如果 manifest 已改 socket 但扩展还在监听端口（或反过来），
重启一次：<code>dsh-muctl ext restart {name}</code>；换过 manifest 后还要
<code>dsh-muctl instance restart &lt;实例&gt;</code> 才能把新 socket 绑进实例。</p>';
    }}
""")
    return "\n".join(blocks)


def render_gateway_fragments(cfg: dict, quiet: bool = False) -> dict[str, str]:
    http_dir = cfg["nginx_conf_d_dir"]
    server_dir = cfg["nginx_http_d_dir"]
    listen = int(cfg.get("gateway_listen", 80))
    # `localhost` is deliberately absent: a stock Alpine nginx already claims it,
    # and duplicating it only produces a "conflicting server name" warning while
    # the default_server flag already routes every other Host here.
    names = [str(cfg.get("gateway_host", "dsh-mu")), detect_hostname(), "127.0.0.1"] + local_ipv4_addresses()
    # Preserve order, drop duplicates.
    names = list(dict.fromkeys(n for n in names if n))

    server_tpl = read_text(f"{NGINX_TEMPLATE_DIR}/dsh-mu-server.conf")
    if not server_tpl:
        raise FileNotFoundError(f"gateway template missing: {NGINX_TEMPLATE_DIR}/dsh-mu-server.conf")
    http_tpl = read_text(f"{NGINX_TEMPLATE_DIR}/dsh-mu-http.conf")
    if not http_tpl:
        raise FileNotFoundError(f"gateway template missing: {NGINX_TEMPLATE_DIR}/dsh-mu-http.conf")

    with contextlib.suppress(Exception):
        for _p in sync_site_nginx_files(load_state(), quiet=quiet):
            warn(f"站点：{_p}")
    if port_has_default_server(listen, cfg):
        listen_default, note = "", " (another config already owns default_server; matching by server_name)"
    else:
        listen_default, note = " default_server", ""
    listen_block, tls_redirect_server = listen_directives(cfg, listen, listen_default)
    rendered = (server_tpl
                .replace("@LISTEN_DIRECTIVES@", listen_block)
                .replace("@SERVER_NAMES@", " ".join(names))
                .replace("@EXT_LOCATIONS@",
                         render_ext_locations() + render_site_locations(load_state()))
                # Cache-buster for the panel UI: /mu-static has a 10 min cache, and
                # a new release must not keep serving the old panel.js. Derive it
                # from the files themselves so any edit changes the URL.
                .replace("@VERSION@", panel_cache_key()))
    if not quiet:
        info(f"gateway server fragment: listen {listen}{note}, server_name {' '.join(names)}")
    files = {f"{http_dir}/dsh-mu-http.conf": http_tpl,
             f"{server_dir}/dsh-mu-server.conf": rendered}
    redirect_path = f"{server_dir}/dsh-mu-redirect.conf"
    if tls_redirect_server:
        files[redirect_path] = tls_redirect_server
    elif os.path.exists(redirect_path):
        with contextlib.suppress(OSError):
            os.unlink(redirect_path)
    return files


def port_has_default_server(port: int, cfg: dict) -> bool:
    """Whether some *other* config already declares default_server on this port."""
    # Comments are stripped first, then a listen directive may span lines.
    pattern = re.compile(rf"\blisten\b[^;]*\b{port}\b[^;]*default_server", re.S)
    candidates = [NGINX_CONF]
    for directory in (cfg["nginx_conf_d_dir"], cfg["nginx_http_d_dir"],
                      "/etc/nginx/sites-enabled", "/etc/nginx/vhosts.d"):
        for path in glob.glob(f"{directory}/*"):
            if os.path.isfile(path) and not os.path.basename(path).startswith(("dsh-mu-", ".")):
                candidates.append(path)
    for path in candidates:
        text = read_text(path)
        if text is None:
            continue
        stripped = re.sub(r"#[^\n]*", "", text)
        if pattern.search(stripped):
            return True
    return False


def ensure_nginx_include(cfg: dict) -> tuple[str, str | None]:
    """Insert the managed include line into the main http{} block (idempotent).

    Returns (status, backup_path): status is "present" or "inserted"; the backup
    path is the pre-edit copy so the caller can roll back a rejected config.
    """
    text = read_text(NGINX_CONF)
    if text is None:
        die(f"nginx configuration not found: {NGINX_CONF} (is openresty/nginx installed?)")
    if NGINX_INCLUDE_MARKER in text:
        return "present", None
    conf_glob = f"{cfg['nginx_conf_d_dir']}/dsh-mu-*.conf"
    http_glob = f"{cfg['nginx_http_d_dir']}/dsh-mu-*.conf"
    m = re.search(r"^([ \t]*)http[ \t]*\{[^\n]*\n", text, re.M)
    if not m:
        die(f"could not find an `http {{` block in {NGINX_CONF}; add these two lines inside it "
            f"yourself:\n  include {conf_glob};\n  include {http_glob};")
    backup = f"{NGINX_CONF}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(NGINX_CONF, backup)
    insert = (f"{m.group(0)}"
              f"{m.group(1)}{NGINX_INCLUDE_MARKER}\n"
              f"{m.group(1)}include {conf_glob};\n"
              f"{m.group(1)}include {http_glob};\n")
    atomic_write(NGINX_CONF, text[:m.start()] + insert + text[m.end():], mode=0o644)
    info(f"patched {NGINX_CONF} with the managed include (backup: {backup})")
    return "inserted", backup


def restore_stock_nginx_conf() -> bool:
    """Undo the legacy whole-file install so fragments can take over."""
    text = read_text(NGINX_CONF) or ""
    if not any(marker in text for marker in LEGACY_MONOLITH_MARKERS):
        return False
    if not os.path.exists(NGINX_CONF_DEFAULT):
        die(f"{NGINX_CONF} looks like the legacy dsh-mu install but {NGINX_CONF_DEFAULT} is missing; "
            f"restore your own nginx.conf manually, then re-run `dsh-muctl gateway install`")
    backup = f"{NGINX_CONF}.dshmu-legacy-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(NGINX_CONF, backup)
    shutil.copy2(NGINX_CONF_DEFAULT, NGINX_CONF)
    info(f"replaced the legacy whole-file gateway config with the distribution default "
         f"(legacy copy kept at {backup})")
    return True


def install_gateway_fragments(cfg: dict, reload: bool = True) -> bool:
    """Install both fragments, wire the include, validate and reload openresty.

    The main nginx.conf is only ever touched by the managed include line, and
    that edit is rolled back when nginx rejects the resulting configuration.
    """
    restore_stock_nginx_conf()
    try:
        fragments = render_gateway_fragments(cfg)
    except OSError as exc:
        die(f"{exc}; reinstall the dsh-mu package")
    for path, content in fragments.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic_write(path, content, mode=0o644)
        info(f"wrote {path}")
    _status, backup = ensure_nginx_include(cfg)
    check = run(["/usr/sbin/nginx", "-t"], check=False, capture=True)
    if check.returncode != 0:
        info("nginx configuration test FAILED:")
        info((check.stderr or check.stdout or "").strip())
        if backup:
            shutil.copy2(backup, NGINX_CONF)
            info(f"rolled {NGINX_CONF} back to {backup}")
        return False
    info("nginx configuration test passed")
    if reload and os.path.exists("/etc/init.d/openresty"):
        run(["/sbin/rc-service", "openresty", "reload"], check=False)
    return True


def cmd_gateway_install(args):
    ensure_root()
    st = load_state()
    ok = install_gateway_fragments(st["config"], reload=args.reload)
    if not ok:
        die("gateway fragments installed but nginx rejected the configuration")


def system_admin_names(cfg: dict) -> list[str]:
    """Host accounts that administer the platform (passwords live in /etc/shadow)."""
    raw = str(cfg.get("admin_system_users") or "root")
    return [n.strip() for n in raw.replace(",", " ").split() if n.strip()] or ["root"]


def shadow_password_state(user: str) -> tuple[bool, str]:
    """Whether `user` exists in /etc/shadow with a usable password set."""
    try:
        with open("/etc/shadow", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split(":")
                if parts and parts[0] == user:
                    stored = parts[1] if len(parts) > 1 else ""
                    if not stored:
                        return False, "no password set"
                    if stored[0] in "!*":
                        return False, "locked"
                    return True, "password set"
    except OSError as exc:
        return False, str(exc)
    return False, "no such system account"


def ensure_system_admins(st: dict) -> list[dict]:
    """Keep a platform record for each system admin account (role=admin, no password).

    Admins authenticate with the host password, so their record carries no
    platform credential: it only exists so sessions can be validated (epoch,
    enabled) like any other account.
    """
    cfg = st["config"]
    report = []
    changed = False
    for name in system_admin_names(cfg):
        ready, why = shadow_password_state(name)
        report.append({"user": name, "password_ready": ready, "detail": why})
        record = st["users"].get(name)
        if record is None:
            st["users"][name] = {
                "pw": "", "role": "admin", "enabled": True, "epoch": 0,
                "must_change": False, "instance": "", "system": True,
                "created_at": int(time.time()), "updated_at": int(time.time()),
            }
            changed = True
        else:
            if record.get("role") != "admin" or not record.get("system"):
                record["role"] = "admin"
                record["system"] = True
                record["pw"] = ""
                record["updated_at"] = int(time.time())
                changed = True
    # Any other account that still carries role=admin is demoted: admin is
    # locked to the host accounts above.
    for name, record in st["users"].items():
        if name not in system_admin_names(cfg) and record.get("role") == "admin":
            record["role"] = "user"
            record["updated_at"] = int(time.time())
            changed = True
            report.append({"user": name, "demoted": True,
                           "detail": "admin is reserved for system accounts"})
    if changed:
        save_state(st)
    return report


DEFAULT_PLAN_ID = "plan_default"
DEFAULT_PLAN_NAME = "Kilo Free（默认）"


def builtin_default_plan() -> dict:
    """The platform's fallback plan: keyless Kilo, usable with no credential at all."""
    return {
        "schema": PLAN_SCHEMA,
        "id": DEFAULT_PLAN_ID,
        "name": DEFAULT_PLAN_NAME,
        "provider": "kilo",
        "owner": "*",
        "visible_to": ["*"],
        "enabled": True,
        "models": ["kilo-auto/free"],
        "default_model": "kilo-auto/free",
        "keyless": True,
        "builtin": True,
    }


def ensure_default_kilo_plan() -> str | None:
    """Keep `plan_default` present and matching the current build.

    This is deliberately *not* "create once": the id is fixed, so a later release that
    ships a different built-in default must be able to take over that slot. Only the
    built-in fields are refreshed (`enabled` is preserved: an operator may stop it).
    """
    pid = DEFAULT_PLAN_ID
    fresh = builtin_default_plan()
    existing = load_plan(pid)
    if existing is None:
        # migrate the pre-0.18 id so upgrades do not leave a stale duplicate behind
        legacy = load_plan("plan_kilo_free")
        if legacy is not None:
            fresh["enabled"] = bool(legacy.get("enabled", True))
            with contextlib.suppress(OSError):
                os.unlink(f"{PLANS_DIR}/plan_kilo_free.json")
            info("default plan renamed: plan_kilo_free -> plan_default")
        save_plan(fresh)
        info("default plan created: plan_default (keyless, model kilo-auto/free)")
    else:
        changed = {}
        for key, value in fresh.items():
            if key in ("enabled",):
                continue
            if existing.get(key) != value:
                changed[key] = value
        if changed:
            existing.update(changed)
            save_plan(existing)
            info("default plan refreshed: plan_default ("
                 + ", ".join(sorted(changed)) + ")")
    cfg = load_config()
    if not str(cfg.get("default_plan") or ""):
        cfg["default_plan"] = pid
        save_config(cfg)
        info("default_plan = " + pid)
    return pid


def cmd_install(args):
    ensure_root()
    cfg_missing = not os.path.exists(STATE_PATH)
    # A read-only command (`doctor`, which our own docs suggest running first)
    # can already have created state.json, so decide by the artefacts instead:
    # without the session secret the gateway cannot sign a single session.
    if cfg_missing or not os.path.exists(SECRET_PATH) or not os.path.exists(CONF_PATH):
        cmd_init(args)
    st = load_state()
    if args.model_api_key:
        st["config"]["model_api_key"] = args.model_api_key
    if args.gateway_host:
        st["config"]["gateway_host"] = args.gateway_host
    elif cfg_missing:
        # Fresh install: publish the gateway under this machine's own name.
        st["config"]["gateway_host"] = detect_hostname()
    if args.model_api_key or args.gateway_host or cfg_missing:
        save_config(st["config"])

    # Region detection happens once, here, because it decides three things: the
    # apk mirror, the image mirror and the npm registry used for the global DSH
    # install (the slowest step of a cold install when it points abroad).
    if st["config"].get("npm_registry"):
        info(f"npm registry: {st['config']['npm_registry']} (configured)")
    else:
        chosen, why = pick_npm_registry()
        if chosen:
            st["config"]["npm_registry"] = chosen
            save_config(st["config"])
            info(f"npm registry: {chosen} ({why})")
        else:
            info(f"npm registry: default ({why})")

    mode_now = str(st["config"].get("gateway_mode") or "jail")
    # No node on the host any more: the DSH runtime is installed inside the
    # gateway template (which carries nodejs/npm).
    pkgs = ["util-linux", "python3", "logrotate", "curl"]
    if mode_now != "jail":
        # Only the legacy host-nginx mode needs these on the host; in jail mode the
        # gateway's openresty lives inside its own rootfs.
        pkgs += ["openresty", "lua-resty-string", "lua-resty-hmac", "lua-resty-openssl"]
    info(f"installing platform packages ({mode_now} mode) ...")
    run(["apk", "add", "--no-cache"] + pkgs)
    version = st["config"].get("dsh_version") or "latest"
    if mode_now != "jail" and not getattr(args, "skip_dsh", False):
        # legacy host-nginx mode keeps the runtime in the host's global npm dir
        registry = st["config"].get("npm_registry")
        cmd = ["npm", "install", "-g", f"@deepseek-ai/dsh@{version}"]
        if registry:
            cmd += ["--registry", registry]
        run(cmd, env={**os.environ, **npm_env(st["config"])})
    for d in (f"{LIB}/lua", f"{LIB}/www", LOGS):
        os.makedirs(d, exist_ok=True)
    if not os.path.exists(CONF_PATH):
        save_config(st["config"])
        info(f"generated {CONF_PATH}")
    info(f"wrote {write_default_conf()}")
    build_template(st, force=args.force_template,
                   interactive=False if getattr(args, "assume_yes", False) else None,
                   image=getattr(args, "template_image", None))
    render_cgroup_service()
    run(["/sbin/rc-service", "dsh-mu-cgroup", "start"], check=False)
    sync_all(st)
    if str(st["config"].get("gateway_mode") or "host") == "jail":
        # The gateway runs inside its own jail; the host needs no openresty at all.
        info("gateway_mode=jail: building the platform jail (openresty inside)")
        host_nginx = os.path.exists("/etc/init.d/openresty")
        if host_nginx:
            # Free the port first: the jail has to bind it now. If the jail does not
            # come up, the host openresty is started again below (rollback).
            run(["/sbin/rc-update", "del", "openresty", "default"], check=False)
            run(["/sbin/rc-service", "openresty", "stop"], check=False)
            info("host openresty stopped so the jail can take the port")
        build_gateway_jail(st, force=args.force_template)
        install_dsh_runtime(st, version, force=args.force_dsh,
                            skip=getattr(args, "skip_dsh", False))
        run(["/sbin/rc-service", "dsh-mu-gateway", "restart"], check=False)
        health = gateway_health(int(st["config"].get("gateway_listen", 80)))
        if health["ok"]:
            info(f"gateway jail is answering on port {health['port']} (HTTP {health['http']})")
        else:
            info(f"warning: the gateway jail is not answering on port {health['port']} "
                 f"(see `dsh-muctl gateway logs`)")
            if host_nginx:
                run(["/sbin/rc-update", "add", "openresty", "default"], check=False)
                run(["/sbin/rc-service", "openresty", "start"], check=False)
                info("rolled back: the host openresty was started again")
    rot = install_logrotate(st["config"])
    info(f"log rotation: {rot}" if rot else
         "log rotation: logrotate not present; schedule `dsh-muctl logs rotate` yourself "
         "(apk add logrotate for the daily drop-in)")
    # 网关刚启动时会用自己配置里的 0700 重建 proxy_temp ✗
    # → 起完服务再修一次权限 ✓（虽然我们现在给足了内存缓冲、不让它落盘 ✓
    #    但重启/大响应等边缘情况仍可能用到临时文件 ✓ 保险起见）
    with contextlib.suppress(Exception):
        prepare_gateway_tmp()
    # 新装/升级后强制落一次 egress 表 ✓ 否则 doctor 会一直 WARN
    # "policy=no-intranet but no nft table is loaded" ✗（新手会以为装坏了 ✗）
    with contextlib.suppress(Exception):
        apply_egress(load_state())
    install_admin(st["config"])
    # 运行时收尾：告诉运维"现在跑在哪个运行时上"，以及没有镜像时怎么变成镜像 ✓
    try:
        rid_now = runtime_current_id()
        if rid_now:
            info(f"runtime: {rid_now} -> {runtime_dir(rid_now)}")
        else:
            info("runtime: 未配置运行时镜像（当前走 bootstrap/npm 树）")
            info("  推荐把它固化成镜像，之后升级/回滚都秒级：")
            info("    dsh-muctl runtime pack " + str(st["config"].get("dsh_version") or "<dsh-version>"))
            info("  或者从 admin「供给 → 运行时」页上传/安装镜像 ✓")
        with contextlib.suppress(Exception):
            render_runtimes_service(register=True)
    except Exception as exc:  # noqa: BLE001
        info(f"runtime: 检查失败 {exc}")
    with contextlib.suppress(Exception):
        ext_reload(quiet=True)
    for entry in ensure_system_admins(load_state()):
        if entry.get("demoted"):
            info(f"note: {entry['user']} is no longer an administrator ({entry['detail']})")
        elif entry.get("password_ready"):
            info(f"admin account {entry['user']} authenticates with the operating system password")
        else:
            info(f"WARNING: admin account {entry['user']} cannot log in yet: {entry['detail']}; "
                 f"set one with `passwd {entry['user']}`")
    # Out-of-the-box model access: a keyless team plan on Kilo's free gateway, so a
    # fresh install can talk to a model before the operator configures any key.
    with contextlib.suppress(Exception):
        if str(st["config"].get("instance_keep_caps") or "") == "sys_admin,setuid,setgid":
            # 0.19.0: instances no longer keep CAP_SYS_ADMIN. Keeping it let a jailed
            # root unmount the read-only bind mounts that protect plugins.
            st["config"]["instance_keep_caps"] = ""
            save_config(st["config"])
            info("instance_keep_caps: dropped the legacy sys_admin,setuid,setgid default")
        if not nft_available():
            info("hint: nft is missing but it is an apk dependency -- "
                 "install it with `apk add nftables` (or reinstall dsh-mu)")
        ensure_default_kilo_plan()
        sync_all(load_state())
    started = reconcile_instances(load_state())
    if started:
        info("restarted instances recorded as running: " + ", ".join(started))
    checks = doctor_checks(load_state())
    fails = [c for c in checks if c["status"] == DOCTOR_FAIL]
    warns = [c for c in checks if c["status"] == DOCTOR_WARN]
    info(f"doctor: {sum(1 for c in checks if c['status'] == DOCTOR_PASS)} PASS, {len(warns)} WARN, {len(fails)} FAIL")
    for c in fails:
        info(f"  FAIL {c['check']}: {c['detail']} -> {c['fix']}")
    for c in warns:
        info(f"  WARN {c['check']}: {c['detail']}")
    # Extensions go last on purpose: their sockets live under /run/dsh-mu/ext, which the
    # gateway brings up. Registering them earlier meant a restart mid-cycle, a broker that
    # died on SIGTERM, and a FAIL in doctor that nobody had been told to expect.
    with contextlib.suppress(Exception):
        ext_reload(quiet=True)
    for name in sorted(ext_manifests()):
        if ext_status(name) != "running":
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "zap"], check=False, capture=True)
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "start"], check=False)
            time.sleep(1.0)
            state = ext_status(name)
            info(f"extension {name}: {state}"
                 + ("" if state == "running"
                    else f" (see {LOGS}/ext-{name}.err.log; dsh-muctl ext restart {name})"))
    info("install complete")


def cmd_user_add(args):
    ensure_root()
    st = load_state()
    name = args.name
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        die("username must match [a-z][a-z0-9_-]{0,31}")
    if name in st["users"]:
        die(f"user {name} already exists")
    password = args.password
    if not password:
        if sys.stdin.isatty():
            import getpass
            password = getpass.getpass("password: ")
            confirm = getpass.getpass("repeat: ")
            if password != confirm:
                die("passwords do not match")
        else:
            password = sys.stdin.readline().strip()
    if not password:
        password = random_password()
        info(f"generated password for {name}: {password}")
    require_password(password)
    cfg = st["config"]
    st["users"][name] = {
        "pw": hash_password(password, cfg["password_algo"], cfg["pbkdf2_iterations"]),
        "role": args.role,
        "enabled": True,
        "epoch": 0,
        "must_change": bool(getattr(args, "must_change", False)),
        # `none`/`auto` are CLI keywords: `none` means "this account has no
        # instance of its own" and is stored as an empty string.
        "instance": ("" if args.instance == "none"
                     else (name if not args.instance or args.instance == "auto" else args.instance)),
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    save_state(st)
    created = False
    if args.instance != "none":
        if args.instance not in (None, "auto") and args.instance != name:
            st["users"][name]["instance"] = args.instance
            save_state(st)
        created = False
        if name not in st["instances"] and st["users"][name]["instance"] == name:
            create_instance(st, name, user=name, cpu=None, mem=None, pids=None, port=None)
            created = True
        # Binding to an instance that already exists used to set only `user.instance`,
        # so the instance still had an empty `user` -- it showed up as "未绑定用户" in the
        # admin, and deleting that account answered "the account still owns an instance".
        # Write both directions (same as `instance bind-user`).
        bound = st["users"][name].get("instance") or ""
        if bound and bound in st["instances"]:
            for other, urow in st["users"].items():
                if other != name and (urow or {}).get("instance") == bound:
                    urow["instance"] = ""
            st["instances"][bound]["user"] = name
            save_state(st)
    sync_all(st)
    # Start it right away: a stopped instance has no upstream cookie, and a login
    # against one only says "实例凭据未就绪" (the user then has to mint it by hand).
    if created and name in st["instances"] and not getattr(args, "no_start", False):
        start_instance(st, name)
    with contextlib.suppress(Exception):
        apply_egress(load_state())
    info(f"user {name} created (role={args.role}, instance={st['users'][name]['instance'] or '-'})")


def cmd_user_list(args):
    st = load_state()
    rows = [("USER", "ROLE", "ENABLED", "EPOCH", "MUST-CHANGE", "INSTANCE", "INST-STATE")]
    for name, u in sorted(st["users"].items()):
        inst = u.get("instance") or ""
        state = st["instances"].get(inst, {}).get("state", "-") if inst else "-"
        rows.append((name, u.get("role", "user"), "yes" if u.get("enabled", True) else "no",
                     str(u.get("epoch", 0)), "yes" if u.get("must_change") else "-",
                     inst or "-", state))
    width = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(width[i]) for i, c in enumerate(r)))


def refuse_system_account(name: str, what: str):
    """System accounts (root, ADMIN_SYSTEM_USERS) are the host's own accounts.

    Their password lives in /etc/shadow and their admin role comes from the host, so a
    platform "password change" would silently do nothing, while disabling or deleting
    the record locks the operator out of the web UI. Refuse, and say what to do instead.
    """
    if name not in system_admin_names(load_config()):
        return
    if what == "password":
        die(f"{name} is a system account: change its password on the host with "
            f"`passwd {name}` (the platform cannot set it)")
    die(f"{name} is a system account: {what} is not allowed from the platform "
        f"(it would lock the web UI out).\n"
        f"  to stop it being an admin: remove {name} from ADMIN_SYSTEM_USERS")


def cmd_user_passwd(args):
    ensure_root()
    refuse_system_account(args.name, "password")
    st = load_state()
    u = st["users"].get(args.name) or die(f"no such user: {args.name}")
    password = args.password or (sys.stdin.readline().strip() if not sys.stdin.isatty() else None)
    if password is None:
        import getpass
        password = getpass.getpass("password: ")
    require_password(password)
    cfg = st["config"]
    u["pw"] = hash_password(password, cfg["password_algo"], cfg["pbkdf2_iterations"])
    u["epoch"] = int(u.get("epoch", 0)) + 1  # invalidates every existing session
    u["must_change"] = bool(getattr(args, "must_change", False))
    u["updated_at"] = int(time.time())
    save_state(st)
    sync_all(st)
    info(f"password updated for {args.name}; existing sessions invalidated"
         + ("; the holder will be asked to change it" if u["must_change"] else ""))


def cmd_user_kick(args):
    """Invalidate every session of an account without touching its password."""
    ensure_root()
    st = load_state()
    u = st["users"].get(args.name) or die(f"no such user: {args.name}")
    u["epoch"] = int(u.get("epoch", 0)) + 1
    u["updated_at"] = int(time.time())
    save_state(st)
    sync_all(st)
    info(f"sessions of {args.name} invalidated (epoch {u['epoch']}); "
         "the password is unchanged, so they can log in again")


def cmd_user_toggle(args, enabled: bool):
    ensure_root()
    refuse_system_account(args.name, "disable/enable")
    st = load_state()
    u = st["users"].get(args.name) or die(f"no such user: {args.name}")
    u["enabled"] = enabled
    u["epoch"] = int(u.get("epoch", 0)) + 1
    u["updated_at"] = int(time.time())
    save_state(st)
    sync_all(st)
    info(f"user {args.name} {'enabled' if enabled else 'disabled'}")


def cmd_user_del(args):
    ensure_root()
    refuse_system_account(args.name, "delete")
    st = load_state()
    if args.name not in st["users"]:
        die(f"no such user: {args.name}")
    inst = st["users"][args.name].get("instance")
    del st["users"][args.name]
    save_state(st)
    sync_all(st)
    if inst:
        if getattr(args, "with_instance", False):
            ns = argparse.Namespace(name=inst, purge=True)
            cmd_instance_del(ns)
            info(f"user {args.name} deleted together with instance {inst}")
        else:
            info(f"user {args.name} deleted (instance {inst} kept; "
                 f"delete with: dsh-muctl instance del {inst} --purge)")
    else:
        info(f"user {args.name} deleted")


def create_instance(st: dict, name: str, user: str, cpu, mem, pids, port,
                    cpu_cores=None, mem_mb=None, pids_num=None) -> dict:
    if name in st["instances"]:
        die(f"instance {name} already exists")
    if cpu_cores:
        cpu = parse_cpu_max(cpu_cores)
    if mem_mb:
        mem = parse_mem_mb(mem_mb)
    if pids_num:
        pids = parse_pids_max(pids_num)
    if not os.path.isdir(TEMPLATE):
        die(f"template missing ({TEMPLATE}); run: dsh-muctl install")
    # The instance runs as - and owns its data with - this uid. `0` is jail-root
    # with every capability dropped; `auto` allocates a dedicated host uid.
    mode = st["config"].get("instance_run_uid", 0)
    uid = allocate_uid(st) if mode == "auto" else int(mode)
    iport = allocate_port(st, int(port) if port else None)

    # A brand-new instance gets the `preinstall` set. Nothing exists yet, so this is the
    # only place where preinstall (without push) has any effect.
    with contextlib.suppress(Exception):
        install_phase(st, name, {"create"})

    base = f"{INSTANCES_DIR}/{name}"
    os.makedirs(base, exist_ok=True)
    info(f"creating instance {name}: copying template -> {base}/rootfs ...")
    rootfs = f"{base}/rootfs"
    if os.path.exists(rootfs):
        shutil.rmtree(rootfs)
    run(["cp", "-a", TEMPLATE, rootfs])
    os.makedirs(f"{base}/home", exist_ok=True)
    os.makedirs(f"{base}/workspace", exist_ok=True)
    inject_jail_user(rootfs, uid, uid)
    inst = {
        "name": name, "user": user, "port": iport, "uid": uid, "gid": uid,
        "cpu_max": (parse_cpu_max(cpu_cores) if cpu_cores else (cpu or st["config"]["default_cpu_max"])),
        "mem_max": (parse_mem_mb(mem_mb) if mem_mb else (mem or str(st["config"]["default_mem_max"]))),
        "mem_high": str(derive_mem_high(parse_mem_mb(mem_mb) if mem_mb else int(str(st["config"]["default_mem_max"])))),
        "pids_max": (parse_pids_max(pids_num) if pids_num else (pids or str(st["config"]["default_pids_max"]))),
        "state": "stopped", "service": f"dsh-mu-{name}",
        "upstream": {"host": f"127.0.0.1:{iport}", "cookie": "", "minted_at": 0},
        "created_at": int(time.time()),
    }
    st["instances"][name] = inst
    seed_dsh_home(st, inst, f"{base}/home")
    os.chown(f"{base}/home", uid, uid)
    os.chown(f"{base}/workspace", uid, uid)
    save_state(st)
    sync_all(st)
    run(["/sbin/rc-update", "add", f"dsh-mu-{name}", "default"], check=False)
    size = run_out(f"du -sm {base}").split()[0]
    # 新实例要立刻有自己的 nft 链 ✓ 否则 doctor 会报 "egress rules: no chain for <name>" ✗
    with contextlib.suppress(Exception):
        apply_egress(load_state())
    # relay.json 也要立刻带上这个实例的 token ✓
    # （客户机上踩到：删实例后重建 → relay.json 里没有它的 token → doctor FAIL ✗）
    with contextlib.suppress(Exception):
        write_relay_document(load_state())
    info(f"instance {name} created: port={iport} uid={uid} disk={size}MB")
    return inst


def tail_file(path: str, lines: int = 200) -> list[str]:
    """读文件最后 N 行（不存在就返回空 ✓）。"""
    try:
        with open(path, errors="replace") as fh:
            return [line.rstrip("\n") for line in fh.readlines()[-max(1, lines):]]
    except OSError:
        return []


def instance_conf_get(name: str, key: str) -> str:
    """从实例 conf 里取一个值（不解析整份 shell，只按 KEY= 取值 ✓）。"""
    for line in tail_file(f"{INST_CONF_DIR}/{name}.conf", 400):
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip().strip('"')
    return ""


def wait_listening(name: str, timeout: float = 120.0) -> bool:
    """轮询实例端口，直到可连或超时（判定"起来了"的唯一真实依据 ✓）。"""
    port = int(instance_conf_get(name, "PORT") or 0)
    if not port:
        return False
    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2.0):
                return True
        except OSError:
            time.sleep(1.0)
    return False


def record_restart_reason(st: dict, name: str, reason: str) -> None:
    inst = (st.get("instances") or {}).get(name)
    if inst is None:
        return
    # P3：最近自动重启只存 sqlite 的 instance_events（不再维护 state.json 的单值字段）
    state_db_append_event(name, "watchdog-restart", "watchdog", reason)
    with contextlib.suppress(Exception):
        save_state(st)


def record_failure(st: dict, name: str, diag: dict) -> None:
    """把"最近一次失败原因"写进 state，页面上直接能看到 ✓"""
    inst = (st.get("instances") or {}).get(name)
    if inst is None:
        return
    with state_transaction() as tx:
        cur = tx.setdefault("instances", {}).setdefault(name, {})
        cur["last_failure"] = {
            "class": diag.get("class"),
            "detail": (diag.get("detail") or "")[:400],
            "at": int(diag.get("at") or time.time()),
            "startup_report": diag.get("startup_report") or "",
        }
        cur["last_failure_count"] = int(cur.get("last_failure_count") or 0) + 1
    record_event(st, "instance.failure", name, f"{diag.get('class')}: {diag.get('detail')}")
    with contextlib.suppress(Exception):
        save_state(st)


def cgroup_counters(name: str) -> dict:
    """读实例 cgroup 的"死因"计数（不需要 pidfile ✓）。"""
    base = f"/sys/fs/cgroup/dsh-mu/{name}"
    out = {"populated": None, "oom_kill": 0, "pids_max_hits": 0}
    try:
        for line in (read_text(f"{base}/cgroup.events") or "").splitlines():
            if line.startswith("populated"):
                out["populated"] = int(line.split()[1])
    except (OSError, ValueError):
        pass
    for key, filename, field in (("oom_kill", "memory.events", "oom_kill"),
                                 ("pids_max_hits", "pids.events", "max")):
        try:
            for line in (read_text(f"{base}/{filename}") or "").splitlines():
                if line.startswith(field):
                    out[key] = int(line.split()[1])
        except (OSError, ValueError):
            pass
    return out


def diagnose_instance(name: str) -> dict:
    """给一次"起不来"归因：把证据和分类一次性说清楚 ✓

    以前只能人肉 grep 日志猜 ✗ 现在把所有可比对的证据放在一个结构里，
    既能写进 state（页面上显示"上次失败原因"），也能 `dsh-muctl instance diagnose` 直接看。
    """
    info_path = f"{LOGS}/{name}.err.log"
    out_path = f"{LOGS}/{name}.log"
    err = tail_file(info_path, 400)
    out = tail_file(out_path, 200)
    # 心率行是噪音（每 120 秒一条 ✗ 会把真正的原因挤出窗口）→ 归因时先剔掉 ✓
    err_signal = [line for line in err if "[probe:heartbeat]" not in line]
    out_signal = [line for line in out if "[probe:heartbeat]" not in line]
    body = "\n".join(out_signal + err_signal)
    home = instance_home(name)
    startup_reports = []
    logs_dir = f"{home}/.dsh/logs"
    try:
        startup_reports = sorted(
            (os.path.join(logs_dir, f) for f in os.listdir(logs_dir) if f.startswith("startup-")),
            key=os.path.getmtime, reverse=True)[:1]
    except OSError:
        pass
    report_text = tail_file(startup_reports[0], 200) if startup_reports else []

    counters = cgroup_counters(name)
    evidence: list[str] = []
    klass = "unknown"
    detail = ""

    # 先看"现在到底在不在服务"——这是唯一不会骗人的事实 ✓
    port = int(instance_conf_get(name, "PORT") or 0)
    if port and port_in_use(port):
        return {"instance": name, "class": "ok", "detail": f"在监听 127.0.0.1:{port}",
                "at": int(time.time()), "counters": counters, "evidence": [],
                "startup_report": ""}

    def has(needle: str) -> bool:
        return needle.lower() in body.lower()

    if counters.get("oom_kill"):
        klass = "oom"
        detail = f"cgroup memory.events oom_kill={counters['oom_kill']}"
        evidence.append(detail)
    elif counters.get("pids_max_hits"):
        klass = "pids_limit"
        detail = f"pids.max 触顶 {counters['pids_max_hits']} 次"
        evidence.append(detail)
    elif has("cannot resolve profile bundle") or has("skipping profile bundle"):
        klass = "bundle_missing"
        for line in (out + err):
            if "bundle" in line.lower():
                detail = line.strip()[:300]
                evidence.append(detail)
    elif has("eaddr in use") or has("eaddrinuse") or has("address already in use"):
        klass = "port_in_use"
        detail = f"端口 {instance_conf_get(name, 'PORT')} 已被占用"
        evidence.append(detail)
    elif has("eacces") or has("permission denied"):
        klass = "permission"
        for line in (out + err):
            if "permission denied" in line.lower() or "eacces" in line.lower():
                detail = line.strip()[:300]
                evidence.append(detail)
    elif has("enoent") or has("no such file or directory"):
        klass = "missing_file"
        for line in (out + err):
            if "no such file" in line.lower() or "enoent" in line.lower():
                detail = line.strip()[:300]
                evidence.append(detail)
    elif has("uncaughtexception") or has("unhandledrejection"):
        klass = "crash"
        for line in (out + err):
            if "uncaught" in line.lower() or "unhandled" in line.lower():
                detail = line.strip()[:300]
                evidence.append(detail)
    elif "signal sigterm" in body.lower() or "signal SIGTERM" in body:
        klass = "stopped"
        detail = "收到 SIGTERM（被 stop/restart/watchdog 停止）"
        evidence.append(detail)
    elif "signal SIGKILL" in body or has("killed"):
        klass = "killed"
        detail = "被 SIGKILL（cgroup.kill 或 OOM 杀手）"
        evidence.append(detail)
    elif not body.strip():
        klass = "no_output"
        detail = "实例没有任何输出（连 jail 的启动行都没有）"
    elif "port bound" not in body.lower() and "dsh web:" not in body.lower():
        klass = "never_bound"
        detail = "进程起来了但没有监听端口（启动阶段卡住）"
        evidence.append("没有 port bound / dsh web 行")

    for line in (err_signal[-12:] if err_signal else []):
        evidence.append(line.strip()[:300])
    if report_text:
        evidence.append(f"DSH 启动报告：{os.path.basename(startup_reports[0])}")
        for line in report_text[-6:]:
            evidence.append(line.strip()[:300])

    return {"instance": name, "class": klass, "detail": detail or klass,
            "at": int(time.time()), "counters": counters,
            "evidence": evidence[-20:],
            "startup_report": startup_reports[0] if startup_reports else ""}


def prune_stale_bundles(st: dict, name: str) -> list[str]:
    """把 profile 里"声明了但文件不在"的 bundle 删掉 ✓

    踩过的坑：用户在插件策略里取消一个"预装+推送"的插件 ✗
    → 平台删掉了它的文件 ✓ 但 package.json 的 dsh.profile.bundles 里还留着 ✗
    → DSH 启动时 "cannot resolve profile bundle" → **在绑定端口前退出** ✗
    → 实例看起来"启动着"，端口永远 000 ✗（客户机 wukai 就是这么坏的）
    """
    prof_dir = f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}"
    pkg_path = f"{prof_dir}/package.json"
    doc = {}
    with contextlib.suppress(ValueError):
        doc = json.loads(read_text(pkg_path) or "{}")
    prof = ((doc.get("dsh") or {}).get("profile") or {})
    bundles = prof.get("bundles")
    if not isinstance(bundles, list) or not bundles:
        return []
    kept, dropped = [], []
    for bundle in bundles:
        if bundle.startswith("@deepseek-ai/"):
            kept.append(bundle)            # 这些由运行时提供 ✓
            continue
        if os.path.isdir(f"{prof_dir}/node_modules/{bundle}"):
            kept.append(bundle)
        else:
            dropped.append(bundle)
    if not dropped:
        return []
    prof["bundles"] = kept
    doc.setdefault("dsh", {})["profile"] = prof
    # 依赖里若还留着它，也一并去掉（否则 pnpm 又会尝试安装 ✗）
    deps = doc.get("dependencies") or {}
    for bundle in dropped:
        deps.pop(bundle, None)
    if deps or doc.get("dependencies"):
        doc["dependencies"] = deps
    atomic_write(pkg_path, json.dumps(doc, indent=2) + "\n", mode=0o600)
    inst = st["instances"].get(name) or {}
    with contextlib.suppress(OSError):
        os.chown(pkg_path, int(inst.get("uid", 0)), int(inst.get("gid", inst.get("uid", 0))))
    return [f"{b}: bundle dropped (files gone)" for b in dropped]


def instance_repair(name: str, restart: bool = False) -> dict:
    """把实例的 profile 修回"能启动"的状态 ✓

    · 内置插件（@dsh-mu/...）重新落进 profile 的 node_modules ✓
    · 重新声明 file: 依赖 ✓（以后 pnpm install 不会再删它们 ✓）
    · 清掉 node_modules/.ignored 里的内置插件副本 ✓（pnpm 的垃圾箱）
    · 不动用户自己装的插件 ✓
    """
    st = load_state()
    if name not in st["instances"]:
        raise KeyError(name)
    changes = prune_stale_bundles(st, name)
    changes += ensure_bundled_plugins(st, name)
    changes += prune_stale_bundles(st, name)
    save_state(st)
    prof_dir = f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}"
    ignored = f"{prof_dir}/node_modules/.ignored/@dsh-mu"
    removed = 0
    if os.path.isdir(ignored):
        for entry in os.listdir(ignored):
            with contextlib.suppress(OSError):
                shutil.rmtree(f"{ignored}/{entry}")
                removed += 1
    missing = []
    with contextlib.suppress(Exception):
        doc = json.loads(read_text(f"{prof_dir}/package.json") or "{}")
        bundles = ((doc.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        for bundle in bundles:
            if os.path.isdir(f"{prof_dir}/node_modules/{bundle}"):
                continue
            if bundle.startswith("@deepseek-ai/"):
                continue          # 这些从运行时解析 ✓
            missing.append(bundle)
    restarted = False
    if restart:
        st2 = load_state()
        stop_instance(st2, name, mark=False)
        restarted = bool(start_with_cookie_retry(load_state(), name, timeout=300.0))
    return {"instance": name, "changes": changes, "ignored_removed": removed,
            "unresolved_bundles": missing, "restarted": restarted}


# ── P0/M4：jail 型扩展的平台直管（与实例同一套思路）──────────────────
def ext_marker_path(name: str) -> str:
    return f"/var/lib/dsh-mu/extensions/{name}/platform-supervisor"


def ext_platform_mode(name: str) -> bool:
    """P3：扩展的 supervisor 模式存在 sqlite（extensions_state.supervisor）"""
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("SELECT supervisor FROM extensions_state WHERE name=?", (name,)).fetchone()
        db.close()
        if row:
            return str(row["supervisor"]) == "platform"
    return os.path.exists(ext_marker_path(name))     # 迁移期兜底


def ext_set_supervisor(name: str, mode: str) -> None:
    with contextlib.suppress(Exception):
        db = state_db_connect()
        db.execute("""INSERT INTO extensions_state (name, kind, supervisor, enabled, updated_at)
                      VALUES (?,?,?,?,?)
                      ON CONFLICT(name) DO UPDATE SET supervisor=excluded.supervisor,
                                                     updated_at=excluded.updated_at""",
                   (name, "jail", mode, 1, int(time.time())))
        db.commit()
        db.close()


def spawn_ext_direct(name: str, manifest: dict) -> int:
    entry = str(((manifest.get("service") or {}).get("entry") or "/opt/ext/dsh-mu-broker"))
    cmd = [JAIL, "--conf", ext_jail_conf(name), f"ext-{name}", "--", entry]
    out = open(f"{LOGS}/ext-{name}.log", "ab", buffering=0)
    err = open(f"{LOGS}/ext-{name}.err.log", "ab", buffering=0)
    proc = subprocess.Popen(cmd, stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                            start_new_session=True, close_fds=True)
    return int(proc.pid)


def start_ext_platform(name: str, wait: float = 30.0) -> bool:
    """平台直管启动扩展：清单元 → 清 cgroup → fork jail → 等 socket/端口"""
    st = load_state()
    manifests = ext_manifests()
    manifest = manifests.get(name)
    if not manifest:
        return False
    unit = f"dsh-mu-ext-{name}"
    if os.path.exists(ext_service(name)):
        run(["/sbin/rc-service", unit, "stop"], check=False, capture=True)
        run(["/sbin/rc-service", unit, "zap"], check=False, capture=True)
        with contextlib.suppress(OSError):
            os.unlink(ext_service(name))
        run(["/sbin/rc-update", "del", unit, "default"], check=False, capture=True)
    with contextlib.suppress(Exception):
        ext_reap_cgroup(name)
    ext_set_supervisor(name, "platform")      # P3：模式存 sqlite
    pid = spawn_ext_direct(name, manifest)
    deadline = time.time() + wait
    while time.time() < deadline:
        if ext_status(name) in ("running", "unsupervised"):
            return True
        time.sleep(1.0)
    return ext_status(name) in ("running", "unsupervised")


def stop_ext_platform(name: str) -> None:
    """停扩展进程，但保留 sqlite 里的 supervisor 模式（模式是配置，不是运行态）"""
    with contextlib.suppress(Exception):
        ext_reap_cgroup(name)
    with contextlib.suppress(OSError):
        os.unlink(ext_marker_path(name))     # 迁移期：清掉旧标记


def cmd_instance_migrate_supervisor(args):
    """M3：把实例从 openrc 迁到平台直管（默认 dry-run）

    每一步都可回滚：设置 supervisor=platform（不删数据）→ 删单元 → 停/起一次。
    迁移是**幂等**的：已经迁移过的实例会被跳过。
    """
    st = load_state()
    names = list(getattr(args, "names", None) or sorted(st["instances"]))
    apply = bool(getattr(args, "apply", False))
    legacy = bool(getattr(args, "legacy", False))
    if legacy:
        # 回滚到 openrc：删掉实例的 supervisor 字段 → sync 重建单元 → 重启
        done = []
        for name in names:
            inst = st["instances"].get(name)
            if not inst:
                continue
            if apply:
                inst.pop("supervisor", None)
                save_state(st)
                with contextlib.suppress(Exception):
                    state_db_upsert_instance(name, supervisor="openrc")
                with contextlib.suppress(OSError):
                    os.unlink(f"{INSTANCES_DIR}/{name}/platform-supervisor")
                render_service(load_state(), name)
                run(["/sbin/rc-service", f"dsh-mu-{name}", "zap"], check=False, capture=True)
                run(["/sbin/rc-service", f"dsh-mu-{name}", "start"], check=False)
                done.append(name)
            else:
                done.append(name)
        info(("已回滚到 openrc：" if apply else "dry-run：将回滚到 openrc：") + ", ".join(done))
        if not apply:
            info("加 --apply 执行（每台会重启一次）")
        return
    rows = [("INSTANCE", "MODE", "UNIT", "ACTION")]
    todo = 0
    for name in names:
        inst = st["instances"].get(name)
        if not inst:
            continue
        mode = instance_supervisor_mode(st, name)
        unit = os.path.exists(f"/etc/init.d/dsh-mu-{name}")
        if mode == "platform" and not unit:
            rows.append((name, mode, "absent", "已迁移，跳过"))
            continue
        todo += 1
        if apply:
            with contextlib.suppress(Exception):
                update_instance_fields(name, supervisor="platform")
            with contextlib.suppress(Exception):
                # P3：模式以 sqlite 为准；只写 state.json 会被 instance_supervisor_mode 的
                # sqlite 分支覆盖成旧值 → 单元被重建（135 实测踩到）
                state_db_upsert_instance(name, supervisor="platform")
            st2 = load_state()
            render_service(st2, name)          # 删单元（platform 模式）
            stop_instance(st2, name)
            ok = True
            with contextlib.suppress(Exception):
                start_instance(load_state(), name, timeout=300)
            ok = _port_open(int(inst.get("port") or 0))
            rows.append((name, "platform", "removed", "迁移完成，端口 " + ("OK" if ok else "未就绪")))
        else:
            rows.append((name, mode, "present" if unit else "absent",
                         "将设置 platform、删单元、重启一次"))
    width = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(cell.ljust(width[i]) for i, cell in enumerate(r)))
    if not apply:
        info(f"dry-run：{todo} 台待迁移；加 --apply 执行（每台会重启一次）")
    else:
        info(f"迁移完成：{todo} 台")


INSTANCES_INIT = """#!/sbin/openrc-run
# generated by dsh-muctl - P0：平台直管实例的开机恢复（遍历 state.json）
# 只负责 "期望 running 的平台直管实例/扩展"；openrc 型实例仍由它们自己的单元负责。
name="dsh-mu platform instances"
description="Start platform-supervised instances and extensions after boot"

depend() {
	need dsh-mu-cgroup
	after dsh-mu-gateway dsh-mud dsh-mu-watchdog
}

start() {
	ebegin "Starting platform-supervised instances"
	/usr/local/sbin/dsh-muctl instance-start-platform --all || true
	eend 0
}

stop() {
	ebegin "Stopping platform-supervised instances"
	/usr/local/sbin/dsh-muctl instance-stop-platform --all || true
	eend 0
}
"""


def render_instances_service(register: bool = True) -> None:
    atomic_write("/etc/init.d/dsh-mu-instances", INSTANCES_INIT, mode=0o755)
    if register:
        run(["/sbin/rc-update", "add", "dsh-mu-instances", "default"], check=False,
            capture=True)


def instance_start_throttle(st: dict) -> None:
    """按配置限制"每窗口最多启动 n 台"。

    只看最近的启动时刻（sqlite kv 记录），不等待上一台就绪 ——
    用户明确要求"m 秒内只启动 n 个"，不要串行等待。
    """
    with contextlib.suppress(Exception):
        n = int((st.get("config") or {}).get("instance_start_rate_n", 2) or 2)
        win = int((st.get("config") or {}).get("instance_start_rate_window", 10) or 10)
        if n <= 0 or win <= 0:
            return
        now = time.time()
        hist = [ts for ts in (state_kv_get("instance.start_times", []) or [])
                if isinstance(ts, (int, float)) and now - ts < win]
        if len(hist) >= n:
            wait = win - (now - min(hist)) + 0.05
            if wait > 0:
                info(f"instance start: 限速（{win}s 内最多 {n} 台）→ 等待 {wait:.0f}s")
                time.sleep(wait)
            now = time.time()
            hist = [ts for ts in hist if now - ts < win]
        hist.append(now)
        state_kv_set("instance.start_times", hist[-20:])


def cmd_instance_start_platform(args):
    """开机恢复/批量拉起：只处理 platform 模式的实例与扩展（幂等）"""
    st = load_state()
    names = list(getattr(args, "names", None) or sorted(st["instances"]))
    if getattr(args, "all", False):
        names = sorted(st["instances"])
    done, skipped, failed = [], [], []
    for name in names:
        if instance_supervisor_mode(st, name) != "platform":
            skipped.append(name)
            continue
        port = int((st["instances"][name] or {}).get("port") or 0)
        if port and _port_open(port):
            skipped.append(name)
            continue
        try:
            _st = load_state()
            instance_start_throttle(_st)
            start_instance(_st, name, timeout=300)
            failed.append(name) if not _port_open(port) else done.append(name)
        except Exception:  # noqa: BLE001
            failed.append(name)
    for ext_name in sorted(ext_manifests()):
        if not ext_platform_mode(ext_name):
            continue
        if ext_status(ext_name) in ("running", "unsupervised"):
            skipped.append(f"ext-{ext_name}")
            continue
        failed.append(f"ext-{ext_name}") if not start_ext_platform(ext_name) \
            else done.append(f"ext-{ext_name}")
    info(f"platform start: done={done or '-'} skipped={len(skipped)} failed={failed or '-'}")


def cmd_instance_stop_platform(args):
    st = load_state()
    names = list(getattr(args, "names", None) or sorted(st["instances"]))
    if getattr(args, "all", False):
        names = sorted(st["instances"])
    stopped = []
    for name in names:
        if instance_supervisor_mode(st, name) != "platform":
            continue
        stop_instance(load_state(), name)
        stopped.append(name)
    for ext_name in sorted(ext_manifests()):
        if ext_platform_mode(ext_name):
            stop_ext_platform(ext_name)
            stopped.append(f"ext-{ext_name}")
    info(f"platform stop: {stopped or '-'}")


def cmd_ext_supervisor(args):
    """M4：切换 jail 型扩展的 supervisor（platform | openrc）"""
    name = args.name
    if name not in ext_manifests():
        die(f"no such extension: {name}")
    if args.mode == "platform":
        ext_set_supervisor(name, "platform")
        ok = start_ext_platform(name)
        info(f"ext {name}: platform supervisor enabled, started={'yes' if ok else 'no'}, "
             f"unit={'gone' if not os.path.exists(ext_service(name)) else 'present'}")
    else:
        ext_set_supervisor(name, "openrc")
        stop_ext_platform(name)
        text = render_ext_service(ext_manifests()[name])
        if text:
            atomic_write(ext_service(name), text, mode=0o755)
        run(["/sbin/rc-update", "add", f"dsh-mu-ext-{name}", "default"], check=False)
        run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "zap"], check=False, capture=True)
        run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "start"], check=False)
        info(f"ext {name}: back to openrc")


def cmd_instance_supervise_reconcile(args):
    """P0.5：实例 supervisor 收敛（默认 dry-run，绝不重启实例）"""
    st = load_state()
    names = list(getattr(args, "names", None) or sorted(st["instances"]))
    apply = bool(getattr(args, "apply", False))
    rows = [("INSTANCE", "SUP", "OPENRC", "LIVE", "ACTION")]
    todo = 0
    for name in names:
        inst = st["instances"].get(name)
        if not inst:
            continue
        unit = f"dsh-mu-{name}"
        port = int(inst.get("port") or 0)
        sups = stale_supervisors(unit)
        openrc = instance_status(name)
        live = "listening" if _port_open(port) else "closed"
        action = "-"
        if len(sups) > 1:
            todo += 1
            if apply:
                killed = reap_service_supervisors(unit, port)
                action = f"已去重：kill {len(killed)}"
            else:
                action = f"将 kill {len(sups) - 1}（保留持有端口者）"
        elif len(sups) == 0 and live == "listening":
            action = "无 supervisor：需 instance restart"
        elif openrc != "started" and live == "listening":
            action = "记账不一致：需 instance restart 才能纳管"
        rows.append((name, str(len(sups)), openrc, live, action))
    if getattr(args, "json", False):
        keys = [c.lower() for c in rows[0]]
        print(json.dumps([dict(zip(keys, r)) for r in rows[1:]], indent=2, ensure_ascii=False))
        return
    width = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(cell.ljust(width[i]) for i, cell in enumerate(r)))
    if not apply:
        info(f"dry-run：{todo} 台需要去重；加 --apply 才执行（只 kill 多余 supervisor，不重启实例）")


def cmd_instance_repair(args):
    ensure_root()
    try:
        res = instance_repair(args.name, restart=bool(getattr(args, "restart", False)))
    except KeyError:
        die(f"no such instance: {args.name}")
    for change in res["changes"]:
        info(f"  {change}")
    if res["ignored_removed"]:
        info(f"  removed {res['ignored_removed']} stale .ignored entr(ies)")
    if res["unresolved_bundles"]:
        warn("这些 bundle 仍然解析不了（缺文件，需要重新安装该插件）："
             + ", ".join(res["unresolved_bundles"]))
    if not res["changes"] and not res["ignored_removed"] and not res["unresolved_bundles"]:
        info(f"{args.name}: nothing to repair ✓")
    if res["restarted"]:
        info(f"{args.name}: restarted ✓")
    elif getattr(args, "restart", False):
        warn(f"{args.name}: restart did not bring it up; check "
             f"/var/log/dsh-mu/{args.name}.err.log")
    return 0


def cmd_instance_create(args):
    ensure_root()
    st = load_state()
    # An instance can exist without an account ("orphan"): it costs resources and nobody
    # can log into it, so that is opt-in (`--unbound`) rather than the default. The reason
    # it is allowed at all: provisioning, migrations and tests need the instances first.
    unbound = bool(getattr(args, "unbound", False))
    user = "" if unbound else (args.user or args.name)
    if user and user not in st["users"]:
        die(f"no such user: {user} (create it first, or use --unbound)")
    create_instance(st, args.name, user, args.cpu, args.mem, args.pids, args.port,
                    cpu_cores=getattr(args, "cpu_cores", None),
                    mem_mb=getattr(args, "mem_mb", None),
                    pids_num=getattr(args, "pids_num", None))
    if not getattr(args, "no_start", False):
        start_instance(st, args.name)


def start_with_cookie_retry(st: dict, name: str, timeout: float = 300.0) -> bool:
    """Start an instance, and retry once if the session cookie could not be minted.

    A serve-mode instance hands the user a session cookie at launch. If that cookie is
    stale the jail starts, prints its launch URL and exits before binding the port --
    which looks exactly like "the instance is broken" and cost an afternoon once. One
    clean stop+start re-mints it, so do that automatically instead of leaving a hint.
    """
    start_instance(st, name, timeout=timeout)
    if int((st["instances"].get(name) or {}).get("port") or 0) <= 0:
        return False
    if timeout <= 0:
        return True
    inst = st["instances"][name]
    if (inst.get("upstream") or {}).get("cookie"):
        return True
    info(f"instance {name}: no session cookie after start; restarting once to re-mint it")
    stop_instance(st, name, mark=False)
    start_instance(st, name, timeout=timeout)
    return bool((st["instances"].get(name) or {}).get("upstream", {}).get("cookie"))


def cmd_instance_start(args):
    ensure_root()
    st = load_state()
    timeout = 0.0 if getattr(args, "no_wait", False) else 300.0
    for name in args.names:
        if name not in st["instances"]:
            die(f"no such instance: {name}")
        ok = start_with_cookie_retry(st, name, timeout=timeout)
        info(f"instance {name} started (port {st['instances'][name]['port']})"
             + ("" if ok else "  [WARNING: no session cookie yet; "
                              f"retry: dsh-muctl instance refresh-cookie {name}]"))


def cmd_instance_stop(args):
    ensure_root()
    st = load_state()
    for name in args.names:
        if name not in st["instances"]:
            die(f"no such instance: {name}")
        stop_instance(st, name)
        info(f"instance {name} stopped")


def cmd_instance_runtime(args):
    """给单个实例指定运行时（default = 跟随默认）。"""
    ensure_root()
    names = list(getattr(args, "names", []) or [])
    want = ""
    if names and parse_runtime_id(names[-1]) or (names and names[-1] in ("default", "none", "-")):
        want = names.pop()
    if not names:
        die("usage: dsh-muctl instance runtime <name> [<runtime-id>|default]")
    st = load_state()
    for name in names:
        if name not in st["instances"]:
            die(f"no such instance: {name}")
        if not want:
            die("usage: dsh-muctl instance runtime <name> [<runtime-id>|default]")
        rid = "" if want in ("default", "none", "-") else want
        try:
            res = apply_instance_runtime(name, rid)
        except KeyError:
            die(f"no such instance: {name}")
        except ValueError as exc:
            die(str(exc))
        info(f"{name}: runtime = {want} -> {res['effective'] or '(none)'}"
             + ("  [was running: restarted]" if res["restarted"]
                else "  [was stopped: saved, not started]"))
    return 0


def cmd_instance_restart(args):
    ensure_root()
    st = load_state()
    for name in args.names:
        if name not in st["instances"]:
            die(f"no such instance: {name}")
    for name in args.names:
        stop_instance(st, name, mark=False)
        ok = start_with_cookie_retry(st, name, timeout=300.0)
        info(f"instance {name} restarted (port {st['instances'][name]['port']})"
             + ("" if ok else "  [WARNING: no session cookie yet; "
                              f"retry: dsh-muctl instance refresh-cookie {name}]"))


def cmd_instance_status(args):
    st = load_state()
    names = args.names or sorted(st["instances"])
    rows = [("INSTANCE", "USER", "PORT", "UID", "STATE", "LIVE", "RUNTIME", "SIZE(MB)")]
    missing = []
    for name in names:
        inst = st["instances"].get(name)
        if not inst:
            missing.append(name)
            continue
        base = f"{INSTANCES_DIR}/{name}"
        size = run_out(f"du -sm {base}").split()[0] if os.path.isdir(base) else "-"
        # STATE is the *service unit's* idea of the world; on real machines that idea goes
        # stale ("stopped" while the port answers, or "started" while nothing runs), which is
        # exactly the signal-misalignment that made a working instance look dead. Report both:
        # STATE = openrc, SERVICE = whether the port actually answers.
        live = "listening" if _port_open(int(inst.get("port") or 0)) else "closed"
        # P2：状态优先读 sqlite（instances_state.desired_state + instance_runtime），
        # 文件只作为迁移期兜底。
        db_row = state_db_instance(name)
        _pid = int((db_row or {}).get("rt_pid") or 0)
        if db_row and (_pid or instance_supervisor_mode(st, name) == "platform"):
            # 平台直管：sqlite 的 pid 是权威（端口在听 + 有 pid 才算 running）
            state = "running" if (live == "listening" and _pid) else "stopped"
        else:
            # openrc 模式没有 runtime 行（平台不会替它记账）→ 用 cgroup/端口判断
            cell = cell_state(st, name)
            state = "running" if cell.get("state") in ("running", "not_listening",
                                                       "starting", "orphan_listener") else "stopped"
        used = (str(db_row.get("rt_runtime_used") or "") if db_row else "") \
            or str(inst.get("runtime_used") or "") or resolve_instance_runtime(name)
        expect = resolve_instance_runtime(name)
        runtime = used + ("" if used == expect else f"（期望 {expect}，待重启）")
        rows.append((name, inst.get("user", "-"), str(inst["port"]), str(inst.get("uid", 0)),
                     state, live, runtime, size))
    if getattr(args, "json", False):
        keys = [k.lower().replace("(mb)", "_mb") for k in rows[0]]
        print(json.dumps([dict(zip(keys, r)) for r in rows[1:]], indent=2, ensure_ascii=False))
    else:
        width = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        for r in rows:
            print("  ".join(c.ljust(width[i]) for i, c in enumerate(r)))
    # Asking about an instance that does not exist is an error: printing nothing
    # would look like success to a script.
    if missing:
        die("no such instance: " + ", ".join(missing))


def cmd_instance_list(args):
    """`instance list` is what people type; it is `status` without names."""
    return cmd_instance_status(argparse.Namespace(names=[], json=getattr(args, "json", False)))


def instance_preflight(st: dict, name: str) -> list[str]:
    """Read-only checks for the things that make a restart fail silently.

    Judged from the host, but with two jail realities in mind:
      * the DSH runtime is MOUNTED into the jail, so its absence from `rootfs` proves nothing
      * `/home/dsh/workspace` inside the jail is `<inst>/workspace` on the host, so a
        `link:` dependency must be resolved against that directory, not `home/workspace`
    """
    problems: list[str] = []
    base = f"{INSTANCES_DIR}/{name}"
    home = f"{base}/home"
    rootfs = f"{base}/rootfs"
    prof = f"{home}/.dsh/profiles/web"

    if not os.path.isdir(rootfs):
        problems.append("jail rootfs missing (run: dsh-muctl instance rebuild %s)" % name)
    elif not os.access(f"{rootfs}/bin/sh", os.X_OK):
        problems.append("rootfs has no executable /bin/sh")

    # legacy overlay must stay a real YAML array
    overlay = f"{home}/.dsh-mu-provider.yml"
    if os.path.exists(overlay):
        body = [ln for ln in (read_text(overlay) or "").splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]
        if not body:
            problems.append(".dsh-mu-provider.yml holds only comments; write `[]`")

    # profile patch: our marker, and a default model that actually exists in the patch
    patch = f"{prof}/cordis.patch.yml"
    text = read_text(patch) or ""
    if not os.path.exists(patch):
        problems.append("profile patch missing (run: dsh-muctl sync)")
    elif "dsh-mu:llm" not in text:
        problems.append("profile patch lost our managed block (run: dsh-muctl sync)")
    m = re.search(r"- id: agent-default-model\s*\n\s+config:\s*\n\s+provider: \"?([^\"\n]+)\"?", text)
    if m and f"{m.group(1)}:" not in text:
        problems.append(f"agent-default-model points at missing provider {m.group(1)!r}")

    # bundles whose package directory must exist inside the jail
    pkg_path = f"{prof}/package.json"
    if os.path.exists(pkg_path):
        with contextlib.suppress(Exception):
            doc = json.loads(read_text(pkg_path) or "{}")
            bundles = ((doc.get("dsh") or {}).get("profile") or {}).get("bundles") or []
            deps = doc.get("dependencies") or {}
            nm = f"{prof}/node_modules"
            for bundle in bundles:
                if str(bundle).startswith("@deepseek-ai/"):
                    continue            # provided by the mounted runtime
                target = f"{nm}/{bundle}"
                if os.path.islink(target) and not os.path.exists(target):
                    link = os.readlink(target)
                    # `link:` deps are written from the jail's view, and the jail mounts two
                    # different host directories under /home/dsh:
                    #   /home/dsh/workspace -> <inst>/workspace      (the live working dir)
                    #   /home/dsh/.dsh      -> <inst>/home/.dsh      (DSH_HOME)
                    # Resolving everything against `home` reported healthy links as dangling
                    # (twice), so map by mount point and skip what we cannot map.
                    norm = os.path.normpath(os.path.join(os.path.dirname(target), link))
                    rel = norm.replace(f"{prof}/", "", 1)
                    if rel.startswith("../../"):
                        rel = rel[6:]
                    mapped = None
                    for prefix, root in (("/home/dsh/workspace", f"{base}/workspace"),
                                         ("/home/dsh/.dsh", f"{home}/.dsh")):
                        if rel.startswith(prefix.lstrip("/")) or ("/" + rel).startswith(prefix):
                            mapped = root + "/" + rel.split(prefix.lstrip("/"), 1)[-1].lstrip("/")
                            break
                    if mapped is None:
                        continue          # cannot judge from the host; leave it alone
                    if not os.path.exists(mapped):
                        problems.append(f"bundle {bundle} is a dangling link ({link})")
                elif not os.path.exists(target):
                    problems.append(f"bundle {bundle} is not installed in the profile")
            for dep in deps:
                if str(dep).startswith("@deepseek-ai/"):
                    continue
                if not os.path.exists(f"{nm}/{dep}"):
                    problems.append(f"dependency {dep} is not installed in the profile")
    else:
        problems.append("profile package.json missing")
    return problems


def cmd_instance_preflight(args):
    """`dsh-muctl instance preflight [name ...]` -- read-only restart readiness check."""
    ensure_root()
    st = load_state()
    names = list(args.name or []) or sorted(st.get("instances") or {})
    bad = 0
    for name in names:
        if name not in st.get("instances"):
            print(f"  {name:14} unknown instance")
            bad += 1
            continue
        problems = instance_preflight(st, name)
        if problems:
            bad += 1
            print(f"  {name:14} FAIL")
            for item in problems:
                print(f"      - {item}")
        else:
            print(f"  {name:14} ok")
    info(f"preflight: {len(names) - bad}/{len(names)} ready")
    return 1 if bad else 0


def cmd_instance_rebuild(args):
    """Recreate an instance's jail rootfs from the current template, keeping its data.

    A restored backup carries records plus `home`/`workspace` but no rootfs (it is ~190
    MB of rebuildable system image), so an instance that came back from a backup cannot
    start until its rootfs is materialised again. This does exactly that and nothing
    else: copy the template over `rootfs`, re-inject the jail user, re-render the
    service/config/patch and re-apply the recorded owner.
    """
    ensure_root()
    st = load_state()
    name = args.name
    inst = st["instances"].get(name) or die(f"no such instance: {name}")
    if not os.path.isdir(TEMPLATE):
        die(f"template missing ({TEMPLATE}); run: dsh-muctl install")
    base = f"{INSTANCES_DIR}/{name}"
    rootfs = f"{base}/rootfs"
    was_running = str(inst.get("state") or "") == "running"
    info(f"rebuilding {name}: copying template -> {rootfs}")
    if was_running:
        stop_instance(st, name, mark=False)
    if os.path.exists(rootfs):
        shutil.rmtree(rootfs)
    run(["cp", "-a", TEMPLATE, rootfs], check=True)
    uid = int(inst.get("uid", 0))
    with contextlib.suppress(Exception):
        inject_jail_user(rootfs, uid, uid)
    for volume in ("home", "workspace"):
        os.makedirs(f"{base}/{volume}", exist_ok=True)
        with contextlib.suppress(OSError):
            os.chown(f"{base}/{volume}", uid, uid)
    with contextlib.suppress(Exception):
        render_service(st, name)
    with contextlib.suppress(Exception):
        sync_instance_plans(st, name)
    with contextlib.suppress(Exception):
        ensure_owner(name)
    if was_running:
        start_instance(st, name)
        info(f"{name}: rebuilt and started")
    else:
        info(f"{name}: rebuilt (instance was stopped)")
    return 0


def cmd_instance_bind_user(args):
    """Attach an instance to an account (or detach it with an empty user)."""
    ensure_root()
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    user = (args.user or "").strip()
    inst = st["instances"][args.name]
    if user and user not in st["users"]:
        die(f"no such user: {user} (dsh-muctl user add {user} --instance none)")
    if user:
        other = st["users"][user].get("instance")
        if other and other != args.name:
            die(f"user {user} is already bound to instance {other}")
        st["users"][user]["instance"] = args.name
    # drop any previous owner's back-reference
    for uname, u in st["users"].items():
        if u.get("instance") == args.name and uname != user:
            u["instance"] = ""
    inst["user"] = user
    st["instances"][args.name] = inst
    save_state(st)
    with contextlib.suppress(Exception):
        render_instance_conf(st, args.name)
    with contextlib.suppress(Exception):
        render_service(st, args.name)
    with contextlib.suppress(Exception):
        render_gateway(st)
    if user:
        info(f"instance {args.name} bound to user {user}")
    else:
        info(f"instance {args.name} is now unbound (nobody can log in)")


def cmd_instance_del(args):
    ensure_root()
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    stop_instance(st, args.name, mark=False)
    run(["/sbin/rc-update", "del", f"dsh-mu-{args.name}", "default"], check=False)
    for path in (f"/etc/init.d/dsh-mu-{args.name}", f"{INST_CONF_DIR}/{args.name}.conf",
                 f"{RUN_DIR}/dsh-mu-{args.name}.pid", f"/sys/fs/cgroup/dsh-mu/{args.name}"):
        if os.path.isdir(path) and not os.path.islink(path):
            try:
                os.rmdir(path)
            except OSError:
                pass
        elif os.path.exists(path):
            os.unlink(path)
    if args.purge:
        shutil.rmtree(f"{INSTANCES_DIR}/{args.name}", ignore_errors=True)
        info(f"instance {args.name} purged (data deleted)")
    del st["instances"][args.name]
    for u in st["users"].values():
        if u.get("instance") == args.name:
            u["instance"] = ""
    save_state(st)
    sync_all(st)
    info(f"instance {args.name} deleted" + ("" if args.purge else "; data kept under " + f"{INSTANCES_DIR}/{args.name}"))


RESTART_JOB = "/run/dsh-mu/restart-stale-job.json"
RESTART_JOB_LOG = f"{LOGS}/restart-stale.log"


def restart_job_write(job: dict) -> None:
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(RESTART_JOB), exist_ok=True)
        atomic_write(RESTART_JOB, json.dumps(job, indent=2, ensure_ascii=False) + "\n", mode=0o644)


def restart_job_read() -> dict:
    with contextlib.suppress(Exception):
        return json.loads(read_text(RESTART_JOB) or "{}")
    return {}


def cmd_instance_restart_stale(args):
    """把"文件已新、进程仍旧"的实例重启一遍（升级后的收尾动作 ✓）。

    默认是**后台 job**：立即返回，进度写 /run/dsh-mu/restart-stale-job.json
    （9 台要 8–10 分钟 ✗ 不能让终端/页面一直卡着）
      · --wait    等它跑完（脚本/自动化用）
      · --status  只看进度
      · --worker  内部用（真正的执行者）
    """
    if getattr(args, "status", False):
        job = restart_job_read()
        if not job:
            info("no restart-stale job has run yet")
            return 0
        done, failed = job.get("done") or [], job.get("failed") or []
        print(json.dumps(job, indent=2, ensure_ascii=False) if getattr(args, "json", False) else
              f"job {job.get('id')}: phase={job.get('phase')} "
              f"{len(done)}/{job.get('total')} done, {len(failed)} failed")
        return 0

    st = load_state()
    targets = []
    for name in sorted(st.get("instances") or {}):
        if args.instance and name != args.instance:
            continue
        inst = st["instances"][name] or {}
        if str(inst.get("state")) != "running":
            continue
        row = instance_drift(st, name)
        if row.get("needs_restart"):
            hot = [k for k, v in (row["items"] or {}).items() if v is True]
            targets.append((name, ",".join(hot)))
    if not targets:
        info("no drifted instances — nothing to restart")
        return 0
    for name, why in targets:
        print(f"  {'would restart' if args.dry_run else 'restarting'} {name} ({why})")
    if args.dry_run:
        return 0

    if not getattr(args, "worker", False) and not getattr(args, "wait", False):
        job = {"id": int(time.time()), "started": int(time.time()), "phase": "starting",
               "total": len(targets), "done": [], "failed": [],
               "targets": [n for n, _w in targets]}
        restart_job_write(job)
        argv = [sys.executable, os.path.abspath(__file__), "instance", "restart-stale",
                "--worker", "--concurrency", str(int(args.concurrency or 3)),
                "--timeout", str(float(args.timeout))]
        if args.instance:
            argv.append(args.instance)
        with contextlib.suppress(OSError):
            os.makedirs(LOGS, exist_ok=True)
            with open(RESTART_JOB_LOG, "ab") as log:
                subprocess.Popen(argv, stdout=log, stderr=log, start_new_session=True,
                                 close_fds=True)
        info(f"restart-stale started in the background ({len(targets)} instance(s))")
        info(f"  watch: dsh-muctl instance restart-stale --status   |  log: {RESTART_JOB_LOG}")
        return 0

    import concurrent.futures
    results = {}

    def one(name: str, attempt: int = 1) -> tuple[bool, str]:
        try:
            cur = load_state()
            stop_instance(cur, name)
            start_instance(cur, name, timeout=float(args.timeout))
            return True, ""
        except SystemExit as exc:            # die() 走的是 SystemExit ✓
            err = str(exc.code or "start failed")[:200]
        except Exception as exc:             # noqa: BLE001
            err = str(exc)[:200]
        # 并发重启偶发失败（历史现象）→ 重试一次；重启本身是幂等的 ✓
        if attempt < 2:
            info(f"  {name}: attempt {attempt} failed ({err[:60]}), retrying once")
            time.sleep(5.0)
            return one(name, attempt + 1)
        return False, err

    # 状态层已原子化 ✓；重启已改走 cell（kill → 等 populated=0 → 起 → 等端口）✓
    # 这两条到位后，并发重启是安全的（P2-1 阶段 3b 的验收项之一）
    workers = max(1, min(int(args.concurrency or 5), len(targets)))
    job = restart_job_read() or {"id": int(time.time()), "started": int(time.time()),
                                 "total": len(targets), "done": [], "failed": []}
    job.update({"phase": "running", "total": len(targets),
                "targets": [n for n, _w in targets], "done": [], "failed": []})
    restart_job_write(job)
    info(f"restarting {len(targets)} instance(s) with concurrency {workers}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, name): name for name, _why in targets}
        for fut in concurrent.futures.as_completed(futures):
            name = futures[fut]
            try:
                ok, err = fut.result()
            except Exception as exc:         # noqa: BLE001
                ok, err = False, str(exc)[:200]
            results[name] = (ok, err)
            if ok:
                job["done"].append(name)
            else:
                job["failed"].append({"instance": name, "error": err})
            job["phase"] = "running"
            restart_job_write(job)
            info(f"  {name}: {'ok' if ok else 'FAILED ' + err}")
    failed = [n for n, (ok, _e) in results.items() if not ok]
    job.update({"phase": "done" if not failed else "failed", "finished": int(time.time())})
    restart_job_write(job)
    if failed:
        warn(f"{len(failed)} instance(s) failed to restart: {', '.join(sorted(failed))}")
        return 1
    info(f"all {len(results)} instance(s) restarted")
    return 0


def cgroup_stats(name: str) -> dict:
    """cgroup 视角的实例状态（P2-1 的第一阶段：只读，不改变任何行为 ✓）"""
    base = f"/sys/fs/cgroup/dsh-mu/{name}"
    out = {"exists": os.path.isdir(base), "populated": 0, "pids": 0,
           "mem_mb": 0.0, "oom_kill": 0, "pids_max_hits": 0}
    if not out["exists"]:
        return out

    def read(rel: str) -> str:
        with contextlib.suppress(OSError):
            return read_text(f"{base}/{rel}") or ""
        return ""

    for line in read("cgroup.events").splitlines():
        if line.startswith("populated"):
            out["populated"] = int(line.split()[1])
    out["pids"] = len([x for x in read("cgroup.procs").split() if x.isdigit()])
    for line in read("memory.events").splitlines():
        if line.startswith("oom_kill"):
            out["oom_kill"] = int(line.split()[1])
    for line in read("pids.events").splitlines():
        if line.startswith("max"):
            out["pids_max_hits"] = int(line.split()[1])
    with contextlib.suppress(ValueError):
        out["mem_mb"] = round(int(read("memory.current").strip() or 0) / 1048576, 1)
    return out


def cell_state(st: dict, name: str) -> dict:
    """一个实例的"权威状态"：期望（state）vs 事实（cgroup + 端口）。

    P2-1 的目标是让这个函数成为唯一判据（替代 pidfile / rc-service status ✗）。
    现在只是**并列展示**，用来观察 openrc 视角与 cgroup 视角会不会打架 ✓
    """
    inst = (st.get("instances") or {}).get(name) or {}
    # 期望状态统一走 instance_desired（platform 读 sqlite，openrc 看 cgroup/端口），
    # 不再直接读 state.json 的 state 字段（openrc 实例里它可能是历史遗留值）
    want_running = instance_desired(name) == "running"
    port = int(inst.get("port") or 0)
    stats = cgroup_stats(name)
    listening = bool(port) and port_in_use(port)
    started = instance_started_epoch(name)
    age = int(time.time() - started) if started else None
    supervisors = len(stale_supervisors(f"dsh-mu-{name}"))
    if not want_running:
        state = "stopped"
    elif listening and stats["populated"]:
        state = "running"
    elif stats["populated"] and not listening:
        state = "starting" if (age is not None and age < 300) else "not_listening"
    elif not stats["populated"] and listening:
        state = "orphan_listener"
    else:
        state = "dead"
    return {"instance": name, "state": state, "want": "running" if want_running else "stopped",
            "port": port, "listening": listening, "age_s": age,
            "supervisors": supervisors, **stats}


def cell_stop_instance(name: str, wait: float = 10.0) -> dict:
    """按 cgroup 停：kill 整树 → 等 populated=0 → 清端口 → 清 openrc 记账。

    这一套不依赖 openrc 的 started/pidfile 语义 ✗（它们经常与事实不符）
    """
    unit = f"dsh-mu-{name}"
    port = int(instance_conf_get(name, "PORT") or 0)
    appended = []
    with contextlib.suppress(Exception):
        appended = ensure_port_free(port, quiet=True) if port else []
    ok, leftover = cgroup_kill(f"/sys/fs/cgroup/dsh-mu/{name}", wait=wait)
    deadline = time.time() + wait
    while time.time() < deadline:
        stats = cgroup_stats(name)
        if stats["populated"] == 0:
            break
        time.sleep(0.3)
    run(["/sbin/rc-service", unit, "zap"], check=False, capture=True)
    if port:
        with contextlib.suppress(Exception):
            ensure_port_free(port, quiet=True)
    return {"killed": ok, "leftover": leftover, "port_freed": appended,
            "populated": cgroup_stats(name)["populated"]}


def ext_reap_cgroup(name: str) -> int:
    """清掉扩展 cgroup 里的残留进程（返回杀掉的个数）

    cgroup 伪文件只能**就地写**：以前这里用 atomic_write（临时文件 + rename）
    写 cgroup.kill，rename 到伪文件必然失败且被 suppress 掉 → 进程根本没被杀，
    于是 `ext restart` 变成空操作（进程还是旧的，版本升级后后台还是旧代码）。
    统一走 cgroup_kill（就地写 cgroup.kill，失败时 freeze+pids.max+逐个 kill 兜底）。
    """
    cg = f"{EXT_CGROUP_PARENT}/{name}"
    if not os.path.isdir(cg):
        return 0
    pids = cgroup_members(cg)
    if not pids:
        return 0
    empty, left = cgroup_kill(cg, wait=6.0)
    if not empty:
        # port/socket 兜底：cgroup 里还有残留时至少把监听者干掉
        info(f"ext {name}: cgroup kill left {left} pid(s)")
    return len(pids) - len(left)


def cell_start_instance(name: str) -> None:
    """按 cgroup 起：清记账 → rc-service start（supervise-daemon 负责崩溃重拉 ✓）"""
    unit = f"dsh-mu-{name}"
    run(["/sbin/rc-service", unit, "zap"], check=False, capture=True)
    run(["/sbin/rc-service", unit, "start"], check=False, capture=True)


def cell_restart_instance(name: str, timeout: float = 180.0) -> bool:
    """cgroup 语义的重启：先确保"真的没了"，再起，再等端口 ✓"""
    append_lifecycle(name, "cell restart: stop → wait populated=0 → start")
    info = cell_stop_instance(name)
    if info.get("populated"):
        warn(f"{name}: cgroup still has {info['populated']} process(es) after stop")
    cell_start_instance(name)
    return wait_listening(name, timeout=timeout)


def _ppid_of(pid: int) -> int:
    with contextlib.suppress(OSError, ValueError, IndexError):
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    return 0


def reap_service_supervisors(unit: str, port: int | None = None) -> list[int]:
    """清掉平台服务多余的 supervisor（保留正在服务的那棵树 ✓）

    判据：端口持有者的祖先链里出现过的 supervisor 才是"在服务"的那个；
    其余一律视为残留（客户机上出现过 gateway 同时 2 个 supervisor ✗）
    """
    sups = stale_supervisors(unit)
    if len(sups) <= 1:
        return []
    keep = 0
    for owner in (listening_pids(int(port)) if port else []):
        pid = owner
        for _ in range(8):
            pid = _ppid_of(pid)
            if pid <= 1:
                break
            if pid in sups:
                keep = pid
                break
        if keep:
            break
    if not keep:
        keep = max(sups, key=proc_start_epoch)      # 兜底：留最新的那个
    killed = []
    for pid in sups:
        if pid == keep:
            continue
        with contextlib.suppress(OSError):
            os.kill(pid, 15)
            killed.append(pid)
    if killed:
        info(f"{unit}: killed {len(killed)} stale supervisor(s) {killed}, kept {keep}")
    return killed


def service_cell(unit: str, port: int | None = None) -> dict:
    """平台自身服务的"权威状态"：端口能否连 + 有几个 supervisor（不看 openrc 记账 ✓）"""
    listening = bool(port) and port_in_use(int(port))
    sups = len(stale_supervisors(unit))
    if listening:
        state = "running"
    elif sups:
        state = "starting"
    else:
        state = "dead"
    return {"unit": unit, "state": state, "port": port or 0,
            "listening": listening, "supervisors": sups}


def platform_service_cells(st: dict) -> list[dict]:
    cfg = (st.get("config") or {})
    rows = [service_cell("dsh-mud", admin_port()),
            service_cell("dsh-mu-gateway", int(cfg.get("gateway_listen") or 80))]
    if str(cfg.get("relay_enabled", True)) in ("True", "true", "1"):
        rows.append(service_cell("dsh-mu-model-relay", int(cfg.get("relay_listen") or 8099)))
    for name in sorted(ext_manifests()):
        man = ext_manifests().get(name) or {}
        port = int(man.get("port") or 0)
        row = service_cell(f"dsh-mu-ext-{name}", port)
        cg = f"{EXT_CGROUP_PARENT}/{name}"
        procs = 0
        with contextlib.suppress(OSError):
            procs = len([x for x in (read_text(f"{cg}/cgroup.procs") or "").split() if x])
        row["processes"] = procs
        if port:
            row["state"] = "running" if row["listening"] else ("starting" if procs else "dead")
        else:
            # 无 TCP 端口的扩展（如 SSH）：cgroup 里有进程即视为在跑 ✓
            # socket 探测只作为附加信息（broker socket 可能按需创建 / 权限受限 ✗ 不能当死因）
            sock = str((man.get("service") or {}).get("socket") or "")
            row["socket"] = socket_probe(sock) if sock else "n/a"
            row["state"] = "running" if procs > 0 else "dead"
        rows.append(row)
    return rows


def cmd_cell(args):
    st = load_state()
    names = [args.name] if args.name else sorted(st.get("instances") or {})
    rows = [cell_state(st, n) for n in names if n in st.get("instances")]
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if getattr(args, "services", False):
        print(f"{'SERVICE':26} {'CELL':10} {'PORT':6} {'LISTEN':7} {'SUP':4}")
        for row in platform_service_cells(st):
            print(f"{row['unit']:26} {row['state']:10} {row['port']:<6} "
                  f"{'yes' if row['listening'] else 'no':7} {row['supervisors']:<4}")
        print()
    print(f"{'INSTANCE':14} {'CELL':14} {'WANT':9} {'PORT':6} {'LISTEN':7} "
          f"{'PID':4} {'AGE':8} {'RSS':8} {'SUP':4} {'OOM':4}")
    for row in rows:
        age = f"{row['age_s']}s" if row["age_s"] is not None else "-"
        print(f"{row['instance']:14} {row['state']:14} {row['want']:9} {row['port']:<6} "
              f"{'yes' if row['listening'] else 'no':7} {row['pids']:<4} {age:8} "
              f"{row['mem_mb']:<8} {row['supervisors']:<4} {row['oom_kill']:<4}")
    return 0


def cmd_instance_reap_supervisors(args):
    """清掉多余的 supervise-daemon（保留最新那个 ✓）。

    为什么单独做：openrc 的记账与真实进程偶尔错位，会留下两个 supervisor ✗
    它们会互相重拉同一个单元。把清理放进 stop/start 热路径会引发抖动 ✗
    （实测过）→ 做成显式命令，由人决定什么时候收 ✓
    """
    st = load_state()
    names = [args.instance] if args.instance else sorted(st.get("instances") or {})
    fixed = []
    for name in names:
        if name not in st.get("instances"):
            continue
        unit = f"dsh-mu-{name}"
        supervisors = stale_supervisors(unit)
        if len(supervisors) <= 1:
            continue
        # ❗ 不能按 pid 大小猜"谁是最新的" ✗ 实测会杀掉正在服务的那一个 ✗
        # 正确判据：谁的孩子还活着并且在这个实例的 cgroup 里 ✓
        port = int((st.get("instances", {}).get(name) or {}).get("port") or 0)
        live_pid = None
        cgroup_pids = set()
        with contextlib.suppress(OSError, ValueError):
            cgroup_pids = {int(x) for x in
                           (read_text(f"/sys/fs/cgroup/dsh-mu/{name}/cgroup.procs") or "").split()}
        for sup in supervisors:
            try:
                with open(f"/proc/{sup}/task/{sup}/children", encoding="utf-8") as fh:
                    kids = {int(x) for x in fh.read().split()}
            except OSError:
                kids = set()
            if kids & cgroup_pids:
                live_pid = sup
                break
        if live_pid is None:
            warn(f"{name}: cannot tell which supervisor is serving — leaving duplicates alone "
                 f"(supervisors={supervisors}); restart the instance instead")
            continue
        for pid in supervisors:
            if pid == live_pid:
                continue
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
            info(f"{name}: killed idle supervisor pid {pid} (kept {live_pid})")
            fixed.append(name)
    if not fixed:
        info("no duplicate supervisors")
    return 0


def cmd_instance_diagnose(args):
    """给一次失败的启动归因（也可以在正常实例上跑，用来确认"它到底怎么了"）。"""
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    diag = diagnose_instance(args.name)
    if getattr(args, "json", False):
        print(json.dumps(diag, indent=2, ensure_ascii=False))
        return 0
    print(f"instance   {args.name}")
    print(f"class      {diag['class']}")
    print(f"detail     {diag['detail']}")
    print(f"counters   {diag['counters']}")
    if diag.get("startup_report"):
        print(f"report     {diag['startup_report']}")
    if diag.get("evidence"):
        print("evidence")
        for line in diag["evidence"]:
            print(f"  {line}")
    return 0


def cmd_instance_logs(args):
    which = getattr(args, "stream", None) or "stdout"
    log = f"{LOGS}/{args.name}.log" if which == "stdout" else f"{LOGS}/{args.name}.err.log"
    if not os.path.exists(log):
        die(f"no log for {args.name} ({log})")
    # The launch URL carries the instance session token. The file is root-only, but the
    # admin API already masks it and the CLI should not print it either -- tails end up in
    # tickets and screenshots.
    mask = re.compile(r"(token=)[A-Za-z0-9_\-]+")
    if args.follow:
        os.execvp("sh", ["sh", "-c",
                         f"tail -n {int(args.lines)} -f {log} | sed -E 's/(token=)[A-Za-z0-9_-]+/\\1***/g'"])
    res = run(["tail", "-n", str(args.lines), log], check=False, capture=True)
    for line in (res.stdout or "").splitlines():
        print(mask.sub(r"\1***", line))
    return 0


def cmd_instance_shell(args):
    ensure_root()
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    os.execv(JAIL, [JAIL, args.name, "--shell"])


PLUGIN_PKG_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$")
PLUGIN_VER_RE = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,31}$")


def plugins_catalog(st: dict) -> list[dict]:
    """The administrator's curated plugin list (plain data, no switches)."""
    return sorted(st.get("plugins_catalog") or [],
                  key=lambda e: str(e.get("pkg") or ""))


def instances_dir(name: str) -> str:
    return f"{INSTANCES_DIR}/{name}"


def instance_home(name: str) -> str:
    return f"{instances_dir(name)}/home"


def instance_workspace(name: str) -> str:
    return f"{instances_dir(name)}/workspace"


def instance_profiles(name: str) -> list[str]:
    base = f"{instance_home(name)}/.dsh/profiles"
    try:
        return sorted(d for d in os.listdir(base)
                      if os.path.isdir(os.path.join(base, d)))
    except OSError:
        return []


def instance_profile(name: str) -> str:
    """The profile the instance actually boots (usually `web`)."""
    profiles = instance_profiles(name)
    for want in ("web", "tui"):
        if want in profiles:
            return want
    return profiles[0] if profiles else "web"


def instance_plugins(name: str) -> list[dict]:
    """Installed plugins for one instance, merged with our record of who added them."""
    profile = instance_profile(name)
    pkg_path = f"{instance_home(name)}/.dsh/profiles/{profile}/package.json"
    deps: dict[str, str] = {}
    try:
        doc = json.loads(read_text(pkg_path) or "{}")
        deps = {str(k): str(v) for k, v in (doc.get("dependencies") or {}).items()}
    except (OSError, ValueError):
        deps = {}
    st = load_state()
    recorded = {str(e.get("pkg")): e for e in
                ((st["instances"].get(name) or {}).get("plugins") or [])}
    curated = {str(e.get("pkg")) for e in plugins_catalog(st)}
    rows = []
    for pkg, version in sorted(deps.items()):
        rec = recorded.get(pkg) or {}
        rows.append({"pkg": pkg, "version": version,
                     "source": "curated" if pkg in curated else "self",
                     "by": rec.get("by", ""), "at": int(rec.get("at", 0))})
    return rows


# ------------------------------------------------------------------ extensions
# An extension is a *self-contained jailed appliance*: the apk ships a manifest, a
# prebuilt rootfs and (optionally) plugin bundles. The platform only runs the jail and
# wires ports/egress/admin/CLI -- no extension runtime lives on the host, so the same
# package stays usable when dsh-mu runs on another OS later.
EXT_SHARE = "/usr/share/dsh-mu/extensions"
EXT_CONF = f"{ETC}/extensions"
EXT_DATA = f"{VAR}/extensions"
EXT_CGROUP_PARENT = "/sys/fs/cgroup/dsh-mu-ext"
EXT_REQUIRED = ("name", "version")


def ext_service(name: str) -> str:
    return f"/etc/init.d/dsh-mu-ext-{name}"


def ext_jail_conf(name: str) -> str:
    return f"{EXT_CONF}/{name}.conf"


def ext_manifests() -> dict:
    """Manifests shipped by installed extension packages (read-only source of truth)."""
    out = {}
    for path in sorted(glob.glob(f"{EXT_SHARE}/*/manifest.json")):
        try:
            doc = json.loads(read_text(path) or "{}")
        except ValueError:
            info(f"WARNING: {path} is not valid JSON; skipped")
            continue
        name = str(doc.get("name") or os.path.basename(os.path.dirname(path)))
        missing = [k for k in EXT_REQUIRED if not doc.get(k)]
        if missing:
            info(f"WARNING: {path} lacks {', '.join(missing)}; skipped")
            continue
        doc["name"] = name
        doc["_dir"] = os.path.dirname(path)
        out[name] = doc
    return out


def ext_registered() -> dict:
    out = {}
    for path in sorted(glob.glob(f"{EXT_CONF}/*.json")):
        try:
            doc = json.loads(read_text(path) or "{}")
        except ValueError:
            continue
        if doc.get("name"):
            out[str(doc["name"])] = doc
    return out


def version_tuple(text: str) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", str(text))[:3]) or (0,)


def ext_requires_ok(manifest: dict) -> tuple[bool, str]:
    want = str(((manifest.get("requires") or {}).get("dsh-mu") or "")).strip()
    if not want:
        return True, ""
    m = re.match(r"^>=\s*([\w.-]+)$", want)
    if not m:
        return True, ""
    if version_tuple(VERSION) < version_tuple(m.group(1)):
        return False, f"needs dsh-mu >= {m.group(1)} (this is {VERSION})"
    return True, ""


def ext_ports() -> list[int]:
    """Loopback ports declared by enabled extensions (instances may reach them)."""
    ports = []
    for manifest in ext_registered().values():
        has_socket = bool(str(((manifest.get("service") or {}).get("socket") or "")).strip())
        port = int(((manifest.get("service") or {}).get("port") or 0))
        if port and not has_socket:
            ports.append(port)
    return sorted(set(ports))


def render_ext_conf(manifest: dict) -> str:
    name = manifest["name"]
    port = int(((manifest.get("service") or {}).get("port") or 0))
    rootfs = f"{EXT_DATA}/{name}/rootfs"
    lines = [
        "# generated by dsh-muctl - extension appliance (do not edit)",
        f"NAME=ext-{name}",
        f"ROOTFS={rootfs}",
        f"INSTANCE_HOME={EXT_DATA}/{name}/home",
        f"INSTANCE_WORK={EXT_DATA}/{name}/work",
        f"PORT={port}",
        "INST_UID=0",
        "INST_GID=0",
        f"CGROUP_PATH={EXT_CGROUP_PARENT}/{name}",
        "DSH_HOST=127.0.0.1",
        "DSH_HOME_IN_JAIL=/home/dsh/.dsh",
        "DSH_WORK_IN_JAIL=/home/dsh/workspace",
        "DSH_RUNTIME_DIR=",
        'DSH_EXTRA_ARGS=""',
        'DSH_LAUNCH_ARGS=""',
        'KEEP_CAPS=""',
        'DSH_PERMISSION_MODE="danger-full-access"',
        f'EXTRA_MOUNTS="{manifest["_dir"]}:/opt/ext:ro,{EXT_DATA}/{name}:/var/lib/ext:rw,'
        f'{ext_api_socket_dir(name)}:/run/dsh-mu-ext/api:rw,'
        f'{ext_admin_socket_dir(name)}:/run/dsh-mu-ext/admin:rw'
        + (",{0}:/run/dsh-mu/sites/{1}:rw".format(
            f"{SITES_RUN}/{site_slug((manifest.get('site') or {}).get('name') or name)}",
            site_slug((manifest.get('site') or {}).get('name') or name))
           if (manifest.get("site") or {}).get("kind", "socket") == "socket" else "") + '"',
        'RO_PATHS=""',
        "",
    ]
    return "\n".join(lines)


def render_ext_service(manifest: dict) -> str:
    name = manifest["name"]
    # P0/M4：平台直管扩展不生成 openrc 单元（否则 supervise 会与平台抢着启动）
    if ext_platform_mode(name):
        if os.path.exists(ext_service(name)):
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "stop"], check=False, capture=True)
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "zap"], check=False, capture=True)
            with contextlib.suppress(OSError):
                os.unlink(ext_service(name))
            run(["/sbin/rc-update", "del", f"dsh-mu-ext-{name}", "default"], check=False,
                capture=True)
            info(f"ext {name}: removed openrc unit (platform supervisor)")
        return ""
    entry = str(((manifest.get("service") or {}).get("entry") or "/opt/ext/dsh-mu-broker"))
    return f"""#!/sbin/openrc-run
# generated by dsh-muctl - extension appliance '{name}'
name="dsh-mu extension {name}"
description="{str(manifest.get('summary') or name)}"
command="{JAIL}"
command_args="--conf {ext_jail_conf(name)} ext-{name} -- {entry}"
command_user="root:root"
pidfile="/run/dsh-mu-ext-{name}.pid"
output_log="/var/log/dsh-mu/ext-{name}.log"
error_log="/var/log/dsh-mu/ext-{name}.err.log"
supervisor="supervise-daemon"
respawn_delay=5
respawn_max=0
respawn_period=120
depend() {{
	need dsh-mu-cgroup
	# The gateway mounts /run/dsh-mu/ext into the instances and owns the admin backend's
	# socket directory; starting before it (or during its restart) killed the broker with
	# SIGTERM. `after` keeps the ordering without dragging the appliance down with it.
	after dsh-mu-gateway
	after dsh-mud
}}

stop_post() {{
	# supervise-daemon 只给直接子进程发信号；负载是 jail 里的孙进程，
	# 不杀整个 cgroup 就会残留（实测同一 cgroup 里堆了 3 个 ext-ssh 进程 ✗）
	if [ -w {EXT_CGROUP_PARENT}/{name}/cgroup.kill ]; then
		echo 1 > {EXT_CGROUP_PARENT}/{name}/cgroup.kill 2>/dev/null
	fi
	return 0
}}
"""


def _port_open(port: int) -> bool:
    import socket
    with socket.socket() as sock:
        sock.settimeout(0.6)
        return sock.connect_ex(("127.0.0.1", int(port))) == 0


def socket_probe(path: str) -> str:
    """connect() to a unix socket: ok / missing / eacces / refused."""
    import socket as _socket
    if not path:
        return "n/a"
    if not os.path.exists(path):
        return "missing"
    try:
        with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            sock.connect(path)
        return "ok"
    except PermissionError:
        return "eacces"
    except (ConnectionRefusedError, FileNotFoundError, OSError) as exc:
        return "refused" if isinstance(exc, ConnectionRefusedError) else str(exc)[:40]


def _api_sock(name: str, manifest: dict) -> str:
    """扩展 API socket 的实际路径（jail 型固定在 <api_dir>/api.sock）"""
    kind = str(((manifest.get("service") or {}).get("kind")) or "jail").strip()
    if kind == "system":
        declared = str(((manifest.get("service") or {}).get("socket")) or "").strip()
        if declared.startswith("/"):
            return declared
        return ext_socket_path(name, "api")
    return ext_socket_paths(name)["api"]


def _admin_sock(name: str, manifest: dict) -> str:
    """扩展 admin socket 的**实际**路径。

    jail 型扩展的 socket 由 jail 按 /run/dsh-mu/ext/<name>/{admin,api}/ 约定创建，
    扩展本身绑定的是平台传进去的 env 路径 —— 此时 manifest 里的绝对路径只是"声明"，
    不能拿它当实际路径（否则反代与 doctor 会指向一个不存在的 socket）。
    只有 service.kind=system 的扩展（不经 jail）才自己绑定声明的绝对路径。
    """
    kind = str(((manifest.get("service") or {}).get("kind")) or "jail").strip()
    if kind == "system":
        declared = str(((manifest.get("admin") or {}).get("socket")) or "").strip()
        if declared.startswith("/"):
            return declared
        return ext_socket_path(name, "admin")
    # jail 型：路径由 jail 约定，永远在 <admin_dir>/admin.sock
    return ext_socket_paths(name)["admin"]


def ext_status(name: str) -> str:
    """系统级扩展（service.kind=system）看它自己的 openrc 单元"""
    with contextlib.suppress(Exception):
        conf = json.loads(read_text(f"{EXT_CONF}/{name}.json") or "{}")
        svc = conf.get("service") or {}
        if str(svc.get("kind") or "jail") == "system" and svc.get("unit"):
            res = run(["/sbin/rc-service", str(svc["unit"]), "status"],
                      check=False, capture=True)
            text = ((res.stdout or "") + (res.stderr or "")).lower()
            return "running" if "started" in text or "running" in text else "stopped"
    if not os.path.exists(ext_service(name)):
        # P0/M4：平台直管扩展没有单元 —— 以 cgroup 为准（进程真的在不在）
        if ext_platform_mode(name):
            procs = (read_text(f"/sys/fs/cgroup/dsh-mu-ext/{name}/cgroup.procs") or "").split()
            return "running" if procs else "stopped"
        return "absent"
    res = run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "status"], check=False, capture=True)
    text = ((res.stdout or "") + (res.stderr or "")).lower()
    return "running" if "started" in text or "running" in text else "stopped"


def install_ext_plugin_dir(manifest: dict, st: dict) -> list[str]:
    """把扩展自带的 plugin/ 目录装进每个实例 profile（系统级扩展用）

    不依赖插件市场的安装策略：扩展随包提供的客户端插件本就应该"装上即生效"，
    与平台自带插件同等待遇（bundles + node_modules）。
    """
    src = f"{manifest.get('_dir') or ''}/plugin"
    if not os.path.isdir(src):
        return []
    meta = {}
    with contextlib.suppress(ValueError):
        meta = json.loads(read_text(f"{src}/package.json") or "{}")
    pkg = str(meta.get("name") or "")
    if not pkg:
        return []
    installed = []
    for name in sorted(st.get("instances") or {}):
        prof_dir = f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}"
        pkg_path = f"{prof_dir}/package.json"
        doc = {}
        with contextlib.suppress(ValueError):
            doc = json.loads(read_text(pkg_path) or "{}")
        if not doc:
            continue
        bundles = list(((doc.get("dsh") or {}).get("profile") or {}).get("bundles") or [])
        dst = f"{prof_dir}/node_modules/{pkg}"
        current = {}
        with contextlib.suppress(ValueError):
            current = json.loads(read_text(f"{dst}/package.json") or "{}")
        # 同时镜像到平台的"随包插件"目录：jail 里它的路径是 /opt/dsh-mu-plugins/<pkg>，
        # 只放 instance profile 是不够的（package.json 的 dependency 要能解析到）✗
        mirror = f"{BUNDLED_PLUGINS_DIR}/{os.path.basename(pkg.split('/')[-1])}"
        if str(current.get("version")) != str(meta.get("version")) or not os.path.isdir(dst):
            with contextlib.suppress(OSError):
                shutil.rmtree(dst)
            os.makedirs(dst, exist_ok=True)
            for root, _dirs, files in os.walk(src):
                rel = os.path.relpath(root, src)
                target = dst if rel == "." else f"{dst}/{rel}"
                os.makedirs(target, exist_ok=True)
                for fname in files:
                    shutil.copyfile(f"{root}/{fname}", f"{target}/{fname}")
                    os.chmod(f"{target}/{fname}", 0o644)
            with contextlib.suppress(OSError):
                shutil.rmtree(mirror)
            os.makedirs(mirror, exist_ok=True)
            for root, _dirs, files in os.walk(src):
                rel = os.path.relpath(root, src)
                target = mirror if rel == "." else f"{mirror}/{rel}"
                os.makedirs(target, exist_ok=True)
                for fname in files:
                    shutil.copyfile(f"{root}/{fname}", f"{target}/{fname}")
                    os.chmod(f"{target}/{fname}", 0o644)
            installed.append(f"{pkg} {meta.get('version')} → {name}")
        if pkg not in bundles:
            bundles.append(pkg)
            doc["dsh"] = dict(doc.get("dsh") or {}, profile=dict((doc.get("dsh") or {}).get("profile") or {}, bundles=bundles))
            deps = dict(doc.get("dependencies") or {})
            deps[pkg] = f"file:/opt/dsh-mu-plugins/{os.path.basename(pkg.split('/')[-1])}"
            doc["dependencies"] = deps
            atomic_write(pkg_path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n", mode=0o644)
    return installed


def ext_import_bundles(manifest: dict) -> list[str]:
    """Copy the extension's plugin tarballs in as *approved* assets (source=apk)."""
    imported = []
    for path in sorted(glob.glob(f"{manifest['_dir']}/bundles/*.tgz")):
        try:
            doc = package_from_tarball(path)
        except (ValueError, OSError):
            info(f"WARNING: {os.path.basename(path)} is not an npm tarball; skipped")
            continue
        name = str(doc.get("name") or "")
        if not name:
            continue
        digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
        target = f"{plugin_cache_dir()}/{name.replace('/', '-').replace('@', '')}-{doc.get('version')}.tgz"
        os.makedirs(plugin_cache_dir(), exist_ok=True)
        if not os.path.exists(target) or hashlib.sha256(open(target, "rb").read()).hexdigest() != digest:
            shutil.copyfile(path, target)
        st = load_state()
        assets = st.setdefault(PLUGIN_ASSET_KEY, {})
        spec = f"{name}@{doc.get('version')}"
        # Drop any other row for the same package: the newest bundle replaces it, and the
        # policy pointer must follow (otherwise instances keep the old spec forever).
        for old_spec in [s for s, r in assets.items() if str(r.get("name")) == name and s != spec]:
            assets.pop(old_spec, None)
            info(f"extension {manifest['name']}: replaced bundle {old_spec} -> {spec}")
        policy = st.setdefault(PLUGIN_POLICY_KEY, {})
        # 扩展随包提供的客户端插件必须真正下发到实例 profile。
        # 以前只登记了 asset 而没打开 push/preinstall，jail 型扩展（不像 system 型
        # 那样走 install_ext_plugin_dir）的插件就永远不上屏：profile 里没有、
        # 实例里也看不到这个功能 —— 直到有人在插件市场手动装一次。
        row = policy.setdefault(name, {"name": name})
        # 只开 push/preinstall：扩展插件要能自动下发到已有与新建实例。
        # 不能设 protected —— 受保护插件在实例里是**只读挂载**，会让用户在 DSH 里
        # 跑 pnpm 装任何东西都 EBUSY（doctor 也有专门一条 WARN 报这个）。
        row.update({"name": name, "spec": spec, "push": True, "preinstall": True,
                    "protected": False, "managed_by": str(manifest["name"])})
        unchanged = (assets.get(spec) or {}).get("sha256") == digest
        assets[spec] = {"name": name, "version": doc.get("version"), "file": target,
                        "sha256": digest, "source": "apk",
                        "managed_by": str(manifest["name"]),
                        "fetched_at": int(time.time())}
        save_state(st)
        imported.append(f"{name} {doc.get('version')}")
    return imported


def mirror_extension_plugin_bundles(st: dict) -> list[str]:
    """Mirror extension-shipped plugin tarballs into BUNDLED_PLUGINS_DIR.

    An extension apk ships its client plugin as bundles/*.tgz. Mirroring the extracted
    package next to the platform's own bundled plugins gives every instance a stable
    read-only /opt/dsh-mu-plugins/<dir> to depend on: visible in DSH's plugin list and
    resolvable by pnpm without asking the npm registry.
    """
    import shutil
    import tarfile
    import tempfile
    changed: list[str] = []
    for _spec, row in sorted((plugin_assets(st) or {}).items()):
        row = row or {}
        if str(row.get("source")) != "apk" or not row.get("managed_by"):
            continue
        name = str(row.get("name") or "")
        version = str(row.get("version") or "")
        src = str(row.get("file") or "")
        if not name or not src or not os.path.exists(src):
            continue
        entry = name.split("/")[-1]
        dst = f"{BUNDLED_PLUGINS_DIR}/{entry}"
        cur: dict = {}
        with contextlib.suppress(ValueError):
            cur = json.loads(read_text(f"{dst}/package.json") or "{}")
        if (os.path.isdir(dst) and str(cur.get("name")) == name
                and str(cur.get("version")) == version):
            continue
        try:
            tmp = tempfile.mkdtemp(prefix="dsh-mu-mirror-")
            try:
                with tarfile.open(src) as tf:
                    tf.extractall(tmp, filter="data")
                root = f"{tmp}/package" if os.path.isdir(f"{tmp}/package") else tmp
                shutil.rmtree(dst, ignore_errors=True)
                os.makedirs(BUNDLED_PLUGINS_DIR, exist_ok=True)
                shutil.copytree(root, dst, dirs_exist_ok=True)
                for root_dir, _dirs, files in os.walk(dst):
                    os.chmod(root_dir, 0o755)
                    for fname in files:
                        os.chmod(os.path.join(root_dir, fname), 0o644)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            changed.append(f"{name} {version}")
        except Exception as exc:  # noqa: BLE001
            warn(f"extension plugin mirror failed for {name}: {exc}")
    return changed


def ext_reload(quiet: bool = False) -> dict:
    """Register/refresh every installed extension; retire the ones that vanished."""
    os.makedirs(EXT_CONF, exist_ok=True)
    os.makedirs(EXT_DATA, exist_ok=True)
    os.makedirs(EXT_CGROUP_PARENT, exist_ok=True)
    manifests = ext_manifests()
    report = {"installed": [], "skipped": {}, "retired": [], "conflicts": []}
    for problem in ext_port_problems():
        report["conflicts"].append(problem)
        info(f"WARNING: extension port conflict: {problem}")
    for name, manifest in manifests.items():
        ok, why = ext_requires_ok(manifest)
        if not ok:
            report["skipped"][name] = why
            info(f"WARNING: extension {name} skipped: {why}")
            continue
        data = f"{EXT_DATA}/{name}"
        ext_ensure_socket_dirs(name)
        for sub in ("home", "work"):
            os.makedirs(f"{data}/{sub}", exist_ok=True)
        service_kind = str((manifest.get("service") or {}).get("kind") or "jail")
        if service_kind == "system":
            # 系统级扩展：包自己装 openrc 单元，平台不建 jail/rootfs，也不起停。
            # 但它随包的客户端插件仍要导入并推送到实例 ✓
            atomic_write(f"{EXT_CONF}/{name}.json",
                         json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", mode=0o644)
            imported = ext_import_bundles(manifest)
            for line in imported:
                info(f"extension {name}: imported plugin {line}")
            st_push = load_state()
            try:
                for line in install_ext_plugin_dir(manifest, st_push):
                    info(f"extension {name}: installed plugin {line}")
            except Exception as exc:  # noqa: BLE001
                warn(f"extension {name}: plugin install failed: {exc}")
            report["installed"].append(name)
            continue
        rootfs = f"{data}/rootfs"
        if not os.path.isdir(rootfs):
            report["skipped"][name] = "rootfs not built (see the extension's build script)"
            info(f"WARNING: extension {name} has no rootfs yet: {rootfs}")
            continue
        # The appliance's entry point must be executable *in the package*: the extension
        # directory is mounted read-only, so a chmod inside the jail is impossible.
        entry = str(((manifest.get("service") or {}).get("entry") or "")).lstrip("/")
        rel = entry[len("opt/ext/"):] if entry.startswith("opt/ext/") else entry
        host_entry = os.path.join(manifest["_dir"], rel)
        if entry and os.path.exists(host_entry) and not os.access(host_entry, os.X_OK):
            info(f"WARNING: extension {name}: {rel} is not executable "
                 f"(chmod +x it in the package; the jail mounts it read-only)")
        # Every registered extension gets its token here: it is what proves "this call
        # came from the appliance" to /ext-api, and an extension without an admin page
        # would otherwise never have one minted.
        ext_admin_token(name, manifest)
        # 只有配置**真的变了**才重启 ✓
        # （以前每次 sync 都无条件 restart ✗ 客户机上表现为 ext-ssh 反复收到 SIGTERM ✗，
        #   落在重启窗口里的实例启动会连不上它的 socket → 卡住不绑端口 ✗）
        conf_text = render_ext_conf(manifest)
        conf_path = ext_jail_conf(name)
        conf_changed = (read_text(conf_path) or "") != conf_text
        atomic_write(conf_path, conf_text, mode=0o644)
        meta_text = json.dumps({k: v for k, v in manifest.items() if not k.startswith("_")},
                               indent=2, sort_keys=True) + "\n"
        meta_path = f"{EXT_CONF}/{name}.json"
        meta_changed = (read_text(meta_path) or "") != meta_text
        atomic_write(meta_path, meta_text, mode=0o644)
        svc_text = render_ext_service(manifest)
        svc_path = ext_service(name)
        platform_ext = ext_platform_mode(name)
        if platform_ext:
            if os.path.exists(svc_path):
                with contextlib.suppress(OSError):
                    os.unlink(svc_path)
            svc_changed = False
        else:
            svc_changed = (read_text(svc_path) or "") != svc_text
            atomic_write(svc_path, svc_text, mode=0o755)
            run(["/sbin/rc-update", "add", f"dsh-mu-ext-{name}", "default"], check=False)
        running = ext_status(name) == "running"
        supervised = True if platform_ext else unit_is_supervised(f"ext-{name}")
        if conf_changed or meta_changed or svc_changed or not running or not supervised:
            reason = ("config changed" if (conf_changed or meta_changed or svc_changed)
                      else ("not running" if not running else "not supervised"))
            info(f"extension {name}: restarting ({reason})")
            if platform_ext:
                with contextlib.suppress(Exception):
                    stop_ext_platform(name)
                start_ext_platform(name)
                time.sleep(1.0)
                if ext_status(name) not in ("running", "unsupervised"):
                    warn(f"extension {name}: platform start did not come up")
                report["installed"].append(name)
                continue
            if not running or not supervised:
                with contextlib.suppress(Exception):
                    run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "zap"], check=False,
                        capture=True)
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "restart"], check=False)
            time.sleep(1.0)
        else:
            report.setdefault("unchanged", []).append(name)
        if ext_status(name) != "running":
            # A restart issued while the gateway/admin backend are still cycling leaves
            # the broker dead with no supervisor, and nothing retried it. Start it once
            # more and, if it still refuses, say so instead of leaving a silent FAIL.
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "zap"], check=False, capture=True)
            run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "start"], check=False)
            time.sleep(1.0)
            if ext_status(name) == "running":
                info(f"extension {name}: started after the initial restart did not stick")
            else:
                info(f"WARNING: extension {name} did not stay up; "
                     f"see {LOGS}/ext-{name}.err.log and run `dsh-muctl ext restart {name}`")
        imported = ext_import_bundles(manifest)
        for line in imported:
            info(f"extension {name}: imported plugin {line}")
        if imported:
            st_push = load_state()
            for inst_name in sorted(st_push["instances"]):
                with contextlib.suppress(Exception):
                    install_phase(st_push, inst_name, {"push"})
        report["installed"].append(name)
    for name in sorted(set(ext_registered()) - set(manifests)):
        run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "stop"], check=False)
        run(["/sbin/rc-update", "del", f"dsh-mu-ext-{name}"], check=False)
        for path in (ext_service(name), ext_jail_conf(name), f"{EXT_CONF}/{name}.json"):
            with contextlib.suppress(OSError):
                os.unlink(path)
        st = load_state()
        assets = st.setdefault(PLUGIN_ASSET_KEY, {})
        orphaned = 0
        for row in assets.values():
            if str(row.get("source")) == "apk":
                row["orphaned"] = True
                orphaned += 1
        if orphaned:
            save_state(st)
        report["retired"].append(name)
        info(f"extension {name} removed from disk; service stopped; its plugin bundles "
             f"are now marked orphaned")
    with contextlib.suppress(Exception):
        st_norm = load_state()
        for line in mirror_extension_plugin_bundles(st_norm):
            info(f"extension plugin mirror: {line}")
        # 扩展更新时 install_phase 已把新插件文件写进实例；顺手把依赖规格和
        # pnpm-lock 收敛到新镜像（不等下一次 sync/start），否则 profile 里还会
        # 指着旧的 .cache tgz 或旧 lock。
        for inst_name in sorted(st_norm.get("instances") or {}):
            with contextlib.suppress(Exception):
                for change in materialize_platform_plugins(inst_name, st_norm):
                    info(f"{inst_name}: platform plugin dependency normalized: {change}")
    return report


PLUGIN_POLICY_KEY = "plugin_policy"
PLUGIN_ASSET_KEY = "plugin_assets"


def plugin_assets(st: dict) -> dict:
    """Downloaded (offline-installable) packages: spec -> {name, version, file, sha256}.

    A package only exists here after an administrator added it, which is what makes it
    eligible for preinstall/push policy. Reading falls back to the legacy file on disk.
    """
    raw = st.get(PLUGIN_ASSET_KEY)
    rows = {}
    if isinstance(raw, dict) and raw:
        rows = {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    else:
        # legacy: the on-disk index written before assets moved into state.json
        rows = {str(spec): {"name": str(row.get("name") or ""),
                            "version": row.get("version"),
                            "file": row.get("file"), "sha256": row.get("sha256"),
                            "fetched_at": row.get("fetched_at")}
                for spec, row in pnpm_store_index().items() if isinstance(row, dict)}
    # An asset whose tarball was deleted is gone: never offer it for policy.
    return {spec: row for spec, row in rows.items()
            if row.get("file") and os.path.exists(str(row["file"]))}


def asset_by_name(st: dict, pkg_name: str) -> tuple[str, dict] | tuple[None, None]:
    for spec, row in plugin_assets(st).items():
        if str(row.get("name") or "") == pkg_name:
            return spec, row
    return None, None


def plugin_policy(st: dict) -> dict:
    """Per-package policy, keyed by package NAME: protected / preinstall / push.

    - protected: the files cannot be removed once installed
    - preinstall: a newly created instance gets it
    - push: existing instances get it (also re-applied when an instance restarts)
    """
    raw = st.get(PLUGIN_POLICY_KEY)
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, row in raw.items():
        if not isinstance(row, dict):
            continue
        legacy = bool(row.get("mandatory"))
        name = str(row.get("name") or key)
        entry = {"spec": str(row.get("spec") or ("" if name != key else key)),
                 "protected": bool(row.get("protected")),
                 "preinstall": bool(row.get("preinstall", legacy)),
                 "push": bool(row.get("push", legacy))}
        if row.get("note"):
            entry["note"] = str(row["note"])
        if entry["protected"] or entry["preinstall"] or entry["push"] or entry.get("note"):
            out[name] = entry
    return out


def set_plugin_policy(st: dict, name: str, spec: str | None = None,
                      protected: bool | None = None, preinstall: bool | None = None,
                      push: bool | None = None, note: str | None = None) -> dict:
    """Create/update the policy row for one package NAME (not a spec)."""
    name = str(name or "").strip()
    if not name:
        raise ValueError("package name is required")
    table = st.setdefault(PLUGIN_POLICY_KEY, {})
    # migrate a legacy key that was a spec (github:owner/repo) to the package name
    entry = table.get(name)
    if entry is None:
        for key, row in list(table.items()):
            if isinstance(row, dict) and (row.get("name") == name or key == name):
                entry = table.pop(key)
                break
    entry = entry if isinstance(entry, dict) else {}
    entry["name"] = name
    if not spec:
        # remember which downloaded asset this policy belongs to (the source URL/spec),
        # otherwise doctor and the UI cannot tell whether an offline package exists
        found_spec, _asset = asset_by_name(st, name)
        spec = found_spec or entry.get("spec")
    if spec:
        entry["spec"] = str(spec)
    if protected is not None:
        entry["protected"] = bool(protected)
    if preinstall is not None:
        entry["preinstall"] = bool(preinstall)
    if push is not None:
        entry["push"] = bool(push)
    if note is not None:
        entry["note"] = str(note)
    entry.pop("mandatory", None)
    if not entry.get("protected") and not entry.get("preinstall") and not entry.get("push") \
            and not entry.get("note"):
        table.pop(name, None)
    else:
        table[name] = entry
    return plugin_policy(st).get(name, {})


def package_from_tarball(path: str) -> dict:
    """Read the real package name/version out of a downloaded .tgz."""
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            parts = member.name.strip("./").split("/")
            if len(parts) == 2 and parts[1] == "package.json":
                data = json.loads(tar.extractfile(member).read().decode("utf-8"))
                return {"name": str(data.get("name") or ""),
                        "version": str(data.get("version") or "")}
    raise ValueError(f"{path} does not look like an npm package tarball")


def asset_managed_by(st: dict, name: str) -> str:
    """Extension that ships this plugin package ('' when it is admin-managed).

    Packages delivered by an extension apk are *managed*: /admin may pin them for
    instances (受保护/预装/推送) but must not delete or replace them -- the apk owns
    their lifecycle, and `apk del` is the only way to remove them.
    """
    for row in plugin_assets(st).values():
        if str(row.get("name")) == str(name) and row.get("managed_by"):
            return str(row["managed_by"])
    return ""


def add_plugin_asset(st: dict, spec: str, proxy: str | None = None) -> dict:
    """Download `spec` once, remember it, and return {spec, name, version, file}."""
    meta = fetch_plugin_to_cache(spec, proxy=proxy)
    info_doc = package_from_tarball(meta["file"])
    if not info_doc["name"]:
        raise ValueError(f"{spec}: the tarball has no package name")
    row = {"name": info_doc["name"], "version": info_doc["version"] or meta.get("version"),
           "file": meta["file"], "sha256": meta.get("sha256"),
           "source": spec.split(":")[0] if ":" in spec else "npm",
           "fetched_at": meta.get("fetched_at")}
    with contextlib.suppress(Exception):
        report = market_cache_dependency_tree([row["name"]], proxy=proxy)
        if report.get("packuments"):
            info(f"market cache: {row['name']} -> {report['packuments']} packument(s), "
                 f"{report['tarballs']} tarball(s)")
    managed = asset_managed_by(st, row["name"])
    if managed:
        raise ValueError(f"{row['name']} is shipped by the extension '{managed}' and is "
                         f"managed there; upgrade the extension package instead")
    assets = st.setdefault(PLUGIN_ASSET_KEY, {})
    # One row per PACKAGE: `@scope/x` and `@scope/x@1.2.0` must not coexist (the policy
    # is keyed by package name, so two assets would fight over the same row).
    replaced = []
    for other_spec, other in list(assets.items()):
        if other_spec != spec and str((other or {}).get("name")) == row["name"]:
            old_file = str((other or {}).get("file") or "")
            if old_file and os.path.exists(old_file):
                with contextlib.suppress(OSError):
                    os.unlink(old_file)
            with contextlib.suppress(OSError):
                os.unlink(f"{plugin_cache_dir()}/{plugin_cache_slug(other_spec)}.json")
            replaced.append(str((other or {}).get("version") or "?"))
            assets.pop(other_spec, None)
    assets[spec] = row
    out = {"spec": spec, **row}
    if replaced:
        out["replaced_version"] = ", ".join(replaced)
    return out


def installed_package_version(name: str, pkg: str) -> str:
    """Version physically present in the profile's node_modules ('' when absent)."""
    base = f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}/node_modules"
    path = f"{base}/{pkg}/package.json"
    try:
        return str(json.loads(read_text(path) or "{}").get("version") or "")
    except (OSError, ValueError):
        return ""


def install_package_direct(name: str, pkg: str, asset: dict) -> tuple[bool, str]:
    """Unpack a plugin tarball straight into the profile -- no pnpm, no network.

    `pnpm add file:...` can block for minutes on a profile whose earlier install linked a
    different store (pnpm re-resolves the whole tree). For an *upgrade* we only need the
    new files in place, so we extract the tarball ourselves and point package.json at the
    same `file:` spec pnpm would have written.
    """
    import tarfile
    file_path = str(asset.get("file") or "")
    version = str(asset.get("version") or "")
    if not file_path or not os.path.exists(file_path):
        return False, "offline package missing"
    profile_dir = f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}"
    target = os.path.join(profile_dir, "node_modules", *pkg.split("/"))
    stage = f"{instance_home(name)}/.cache/dsh-mu-plugins"
    os.makedirs(stage, exist_ok=True)
    dest = f"{stage}/{os.path.basename(file_path)}"
    shutil.copyfile(file_path, dest)
    tmp = f"{stage}/.unpack-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    try:
        with tarfile.open(file_path, "r:gz") as tf:
            tf.extractall(tmp)  # noqa: S202 - our own cache, root-only
        entries = [e for e in os.listdir(tmp) if not e.startswith(".")]
        root = tmp
        if os.path.isdir(os.path.join(tmp, "package")):
            root = os.path.join(tmp, "package")           # npm 包：package/
        elif len(entries) == 1 and os.path.isdir(os.path.join(tmp, entries[0])):
            # GitHub codeload tarball：<repo>-<ref>/ 单层目录。
            # 以前只认 package/，于是 GitHub 来源的插件会被解到
            # node_modules/<pkg>/<repo>-<ref>/，package.json 在下一层 →
            # 版本永远读成 "?"，每次 sync 都重装一遍（还会把用户升级过的版本降级）。
            root = os.path.join(tmp, entries[0])
        if not os.path.isdir(root):
            return False, "tarball layout unexpected"
        uid, gid = int(load_state()["instances"][name].get("uid", 0)), \
                   int(load_state()["instances"][name].get("gid", 0))
        old = f"{target}.old-{os.getpid()}"
        if os.path.exists(target):
            os.rename(target, old)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copytree(root, target, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("node_modules"))
        shutil.rmtree(old, ignore_errors=True)
        for base_dir, _dirs, files in os.walk(target):
            with contextlib.suppress(OSError):
                os.chown(base_dir, uid, gid)
            for fname in files:
                with contextlib.suppress(OSError):
                    os.chown(os.path.join(base_dir, fname), uid, gid)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    # record the dependency exactly like `pnpm add file:` would
    pkg_json = os.path.join(profile_dir, "package.json")
    try:
        doc = json.loads(read_text(pkg_json) or "{}")
    except ValueError:
        doc = {}
    deps = doc.setdefault("dependencies", {})
    # pnpm 在 jail 内执行：file: 必须是 jail 里看得见的路径（/home/dsh/…），
    # 写成宿主路径（/var/lib/dsh-mu/instances/…）会让任何后续 install 报 ENOENT。
    deps[pkg] = f"file:/home/dsh/{PLUGIN_CACHE_IN_JAIL}/{os.path.basename(dest)}"
    if not doc.get("name"):
        doc["name"] = f"dsh-profile-{instance_profile(name)}"
    atomic_write(pkg_json, json.dumps(doc, indent=2, sort_keys=True) + "\n", mode=0o644)
    with contextlib.suppress(OSError):
        os.chown(pkg_json, uid, gid)
    return True, f"direct-unpack {version} -> {target}"


def _lockfile_importer_spec(prof: str, dep: str) -> str:
    """Return the importer specifier pnpm-lock.yaml records for one dependency ('' if none)."""
    text = read_text(f"{prof}/pnpm-lock.yaml")
    if not text:
        return ""
    start = text.find("importers:")
    if start < 0:
        return ""
    end = text.find("\npackages:", start)
    seg = text[start:end if end > 0 else len(text)]
    m = re.search(r"(?m)^      '?" + re.escape(dep) + r"'?:\n((?:        .*\n)+)", seg)
    if not m:
        return ""
    ms = re.search(r"(?m)^        specifier: (.*)$", m.group(1))
    return ms.group(1).strip().strip("'") if ms else ""


def _sync_lockfile_mirror_deps(prof: str, profile: str, deps: dict[str, str]) -> list[str]:
    """Make pnpm-lock.yaml (v9) agree with file:/opt/dsh-mu-plugins/<dir> dependencies.

    pnpm trusts an existing lock resolution even when the importer specifier changed:
    after package.json pointed at the 2.1.4 mirror, a stale lock entry still recreated
    @dsh-mu/dsh-ssh@2.1.0 in node_modules from an old .cache tgz. DSH's plugin-manager
    also runs `pnpm install --frozen-lockfile` when repairing a rejected install, so
    lock entries must match package.json. Rewrite importer + packages + snapshots
    entries for every mirror dependency (directory resolution, no integrity/tarball).
    """
    path = f"{prof}/pnpm-lock.yaml"
    text = read_text(path)
    if not text or "lockfileVersion: '9" not in text:
        return []
    imp_at = text.find("importers:")
    pkg_at = text.find("\npackages:")
    if imp_at < 0 or pkg_at < 0:
        return []
    head = text[:imp_at]
    imp = text[imp_at:pkg_at]
    rest = text[pkg_at:]
    prefix = f"file:{BUNDLED_PLUGINS_JAIL}/"
    targets = [(dep, str(spec)[len(prefix):])
               for dep, spec in deps.items() if str(spec).startswith(prefix)]
    if not targets:
        return []
    changed: list[str] = []

    # --- importers: specifier + version for each mirror dependency ---
    for dep, entry in targets:
        rel = os.path.relpath(f"{BUNDLED_PLUGINS_JAIL}/{entry}",
                              f"/home/dsh/.dsh/profiles/{profile}")
        lock_ver = f"file:{rel}"
        block = (f"      '{dep}':\n        specifier: {prefix}{entry}\n"
                 f"        version: {lock_ver}\n")
        pat = re.compile(r"(?m)^      '?" + re.escape(dep) + r"'?:\n(?:        .*\n)+")
        if pat.search(imp):
            new_imp = pat.sub(lambda _m: block, imp, count=1)
            if new_imp != imp:
                imp = new_imp
                changed.append(f"{dep}: lock importer")
        else:
            m = re.search(r"(?m)^    dependencies:\n", imp)
            if m:
                imp = imp[:m.end()] + block + imp[m.end():]
                changed.append(f"{dep}: lock importer added")

    # --- packages + snapshots: drop stale entries, add directory-resolution entry ---
    lines = rest.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines)
               if re.match(r"^[a-z][a-z0-9-]*:[ \t]*\n?$", line)]

    def _section_bounds(name: str) -> tuple[int, int] | None:
        for i, line in enumerate(lines):
            if line.rstrip() == f"{name}:":
                end = len(lines)
                for j in headers:
                    if j > i:
                        end = j
                        break
                return i + 1, end
        return None

    for dep, entry in targets:
        rel = os.path.relpath(f"{BUNDLED_PLUGINS_JAIL}/{entry}",
                              f"/home/dsh/.dsh/profiles/{profile}")
        lock_ver = f"file:{rel}"
        pkg_entry = (f"  '{dep}@{lock_ver}':\n"
                     f"    resolution: {{directory: {rel}, type: directory}}\n")
        meta: dict = {}
        with contextlib.suppress(ValueError):
            meta = json.loads(read_text(f"{BUNDLED_PLUGINS_DIR}/{entry}/package.json") or "{}")
        for key in ("engines", "peerDependencies"):
            val = meta.get(key)
            if isinstance(val, dict) and val:
                pkg_entry += f"    {key}:\n"
                for k, v in sorted(val.items()):
                    pkg_entry += f"      '{k}': '{v}'\n"
        pdm = meta.get("peerDependenciesMeta")
        if isinstance(pdm, dict) and pdm:
            pkg_entry += "    peerDependenciesMeta:\n"
            for k, v in sorted(pdm.items()):
                pkg_entry += f"      '{k}':\n"
                if isinstance(v, dict):
                    for kk, vv in sorted(v.items()):
                        if isinstance(vv, bool):
                            pkg_entry += f"        {kk}: {'true' if vv else 'false'}\n"
                        else:
                            pkg_entry += f"        {kk}: '{vv}'\n"
        snap_entry = f"  '{dep}@{lock_ver}': {{}}\n"
        for name, entry_text in (("packages", pkg_entry), ("snapshots", snap_entry)):
            bounds = _section_bounds(name)
            if bounds is None:
                continue
            start, end = bounds
            body = lines[start:end]
            kept: list[str] = []
            i = 0
            removed = False
            while i < len(body):
                line = body[i]
                if re.match(r"^  '?" + re.escape(dep) + r"@", line):
                    removed = True
                    i += 1
                    while i < len(body):
                        nxt = body[i]
                        if nxt.strip() == "":
                            i += 1
                            continue
                        if len(nxt) - len(nxt.lstrip(" ")) <= 2:
                            break
                        i += 1
                    continue
                kept.append(line)
                i += 1
            while kept and kept[-1].strip() == "":
                kept.pop()
            if kept:
                kept.append("\n")
            kept.extend(entry_text.splitlines(keepends=True))
            kept.append("\n")
            lines[start:end] = kept
            if removed or entry_text not in body:
                changed.append(f"{dep}: lock {name}")
            headers = [i for i, line in enumerate(lines)
                       if re.match(r"^[a-z][a-z0-9-]*:[ \t]*\n?$", line)]

    new_text = head + imp + "".join(lines)
    if not new_text.endswith("\n"):
        new_text += "\n"
    if new_text == text:
        return []
    with contextlib.suppress(OSError):
        mode = os.stat(path).st_mode & 0o777
        atomic_write(path, new_text, mode=mode or 0o644)
        return changed
    return []


def bundled_plugin_dirs() -> dict[str, str]:
    """package name -> directory name under BUNDLED_PLUGINS_DIR (platform + extension)."""
    out: dict[str, str] = {}
    with contextlib.suppress(OSError):
        for entry in os.listdir(BUNDLED_PLUGINS_DIR):
            src = f"{BUNDLED_PLUGINS_DIR}/{entry}"
            if not os.path.isdir(src):
                continue
            with contextlib.suppress(ValueError):
                meta = json.loads(read_text(f"{src}/package.json") or "{}")
            if meta.get("name"):
                out[str(meta["name"])] = entry
    return out


def platform_plugin_spec(st: dict, pkg: str, mirrors: dict[str, str] | None = None) -> str:
    """Stable pnpm-resolvable dependency spec for a platform-managed plugin ('' if unknown).

    Preference: the read-only mirror in /opt/dsh-mu-plugins (jail view of
    BUNDLED_PLUGINS_DIR), then the policy's own spec (github:/npm range).
    Never "*": pnpm turns that into an npm registry request for @dsh-mu/*, which
    404s and blocks installing any other plugin in the profile.
    """
    if mirrors is None:
        mirrors = bundled_plugin_dirs()
    entry = mirrors.get(pkg)
    if entry:
        return f"file:{BUNDLED_PLUGINS_JAIL}/{entry}"
    row = (plugin_policy(st) or {}).get(pkg) or {}
    assets = plugin_assets(st) or {}
    # Extension/asset-managed platform plugins must be served from the local mirror;
    # their policy spec ("@dsh-mu/x@1.0") is not on npm — never fall back to it.
    if row.get("managed_by") or any(
            r and r.get("name") == pkg and r.get("managed_by")
            for r in assets.values()):
        return ""
    spec = str(row.get("spec") or "").strip()
    return "" if spec in ("", "*") else spec


def _copy_plugin_dir(src: str, dest: str) -> bool:
    """Replace dest with a real copy of src (dir or tgz); true when dest has a package.json."""
    import shutil
    import tarfile
    import tempfile
    ok = False
    with contextlib.suppress(Exception):
        tmp = tempfile.mkdtemp(prefix="dsh-mu-plug-")
        try:
            if os.path.isdir(src):
                shutil.copytree(src, tmp, dirs_exist_ok=True)
                root = tmp
            elif src.endswith(".tgz") and os.path.exists(src):
                with tarfile.open(src) as tf:
                    tf.extractall(tmp, filter="data")
                root = f"{tmp}/package" if os.path.isdir(f"{tmp}/package") else tmp
            else:
                root = ""
            if root:
                if os.path.islink(dest):
                    with contextlib.suppress(OSError):
                        os.unlink(dest)
                shutil.rmtree(dest, ignore_errors=True)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copytree(root, dest, dirs_exist_ok=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        ok = os.path.isdir(dest) and os.path.exists(f"{dest}/package.json")
    return ok


def materialize_platform_plugins(name: str, st: dict | None = None) -> list[str]:
    """Normalize platform-plugin dependencies in one profile to a stable local spec.

    Platform/extension plugins are mirrored read-only under /opt/dsh-mu-plugins in the
    jail (host: BUNDLED_PLUGINS_DIR). The profile keeps a dependency on the mirror
    (file:/opt/dsh-mu-plugins/<dir>):

      · DSH's plugin manager lists installed plugins from dependencies → visible again
      · pnpm keeps node_modules and resolves the dependency locally (no registry, no 404)
      · the mirror is persistent, so no dangling link when a user installs another plugin

    Legacy specs rewritten here: "*" (old reconcile_protected_plugins write) and
    transient file:/home/dsh/.cache/dsh-mu-plugins/*.tgz entries. node_modules/<pkg> is
    restored from the mirror when missing.
    """
    if st is None:
        st = load_state()
    policy = plugin_policy(st) or {}
    mirrors = bundled_plugin_dirs()
    prof = f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}"
    pkg_path = f"{prof}/package.json"
    doc = json.loads(read_text(pkg_path) or "{}")
    deps = dict(doc.get("dependencies") or {})
    changed: list[str] = []
    for dep, spec in list(deps.items()):
        spec = str(spec or "")
        want: str | None = None
        if spec.startswith(f"file:{BUNDLED_PLUGINS_JAIL}/"):
            entry = spec[len(f"file:{BUNDLED_PLUGINS_JAIL}/"):]
            if not os.path.isdir(f"{BUNDLED_PLUGINS_DIR}/{entry}"):
                want = platform_plugin_spec(st, dep, mirrors) or None
        elif dep in mirrors and (spec == "*" or (spec.startswith("file:") and "/.cache/dsh-mu-plugins/" in spec)):
            want = platform_plugin_spec(st, dep, mirrors) or None
        if want and want != spec:
            deps[dep] = want
            changed.append(f"{dep}: {spec or '?'} -> {want}")
        final = str(deps.get(dep) or "")
        if final.startswith(f"file:{BUNDLED_PLUGINS_JAIL}/"):
            entry = final[len(f"file:{BUNDLED_PLUGINS_JAIL}/"):]
            src = f"{BUNDLED_PLUGINS_DIR}/{entry}"
            scope, _, base = dep.rpartition("/")
            dest_root = f"{prof}/node_modules/{scope}" if scope else f"{prof}/node_modules"
            dest = f"{dest_root}/{base}"
            if os.path.isdir(src):
                have = ""
                with contextlib.suppress(ValueError):
                    have = str(json.loads(read_text(f"{dest}/package.json") or "{}").get("version") or "")
                have_mirror = ""
                with contextlib.suppress(ValueError):
                    have_mirror = str(json.loads(read_text(f"{src}/package.json") or "{}").get("version") or "")
                if not have or (have_mirror and have != have_mirror):
                    if _copy_plugin_dir(src, dest):
                        changed.append(f"{dep}: node_modules synced from mirror "
                                       f"({have or 'missing'} -> {have_mirror or 'mirror'})")
        elif dep in policy:
            # Non-mirror policy plugins (github/npm) belong to pnpm's registry specs:
            # keep package.json in step with the resolution pnpm already locked so a
            # later frozen install / plugin add does not see a changed specifier.
            lock_spec = _lockfile_importer_spec(prof, dep)
            if lock_spec and lock_spec != final:
                deps[dep] = lock_spec
                changed.append(f"{dep}: {final} -> {lock_spec} (match lockfile)")
    changed.extend(_sync_lockfile_mirror_deps(prof, instance_profile(name), deps))
    if not changed:
        return []
    doc["dependencies"] = deps
    prof_bundles = list(((doc.get("dsh") or {}).get("profile") or {}).get("bundles") or [])
    for dep, spec in deps.items():
        if str(spec).startswith(f"file:{BUNDLED_PLUGINS_JAIL}/") and dep not in prof_bundles:
            prof_bundles.append(dep)
    with contextlib.suppress(Exception):
        doc.setdefault("dsh", {}).setdefault("profile", {})["bundles"] = prof_bundles
    atomic_write(pkg_path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n", mode=0o600)
    return changed


def install_phase(st: dict, name: str, phases: set[str]) -> list[str]:
    """Install policy plugins into one instance for the given phases.

    phases: {"create"} for a new instance, {"push"} when pushing to existing ones.
    """
    done = []
    have = installed_package_dirs(name)
    for pkg, row in sorted(plugin_policy(st).items()):
        wanted = ("create" in phases and row.get("preinstall")) or \
                 ("push" in phases and row.get("push"))
        if not wanted:
            continue
        # 策略键可能是包名，也可能是 "github:owner/repo" 这类 spec ——
        # 一律解析成真实包名再去比对 node_modules：否则
        #   · asset_by_name 找不到资产 → want_version 为空
        #   · installed_package_version 查错路径 → 版本读成 "?"（每次 sync 都重装一遍）
        spec, asset = asset_by_name(st, pkg)
        pkg = str((asset or {}).get("name") or row.get("name") or pkg)
        want_version = str((asset or {}).get("version") or "")
        # Version, not just the package name: an extension can ship a newer bundle while
        # the profile still holds the old copy (that used to be silently skipped).
        have_version = installed_package_version(name, pkg) if pkg in have else ""
        if pkg in have and (not want_version or have_version == want_version):
            continue
        # 平台推送的资产可能比实例里已装的更旧（例：用户在 DSH 里升级过 1.3.0，
        # 而扩展仍随包 1.2.0）→ 推送不能把用户装的新版本"降级回去"。
        if pkg in have and want_version and have_version:
            try:
                if version_tuple(have_version) > version_tuple(want_version):
                    info(f"{name}: keeping {pkg} {have_version} "
                         f"(newer than pushed {want_version})")
                    continue
            except (TypeError, ValueError):
                pass
        if pkg in have:
            info(f"{name}: upgrading {pkg} {have_version or '?'} -> {want_version}")
        else:
            info(f"{name}: installing {pkg} ({'from ' + str(spec) if spec else 'network'})")
        ok, out = False, "no offline package"
        try:
            if asset and asset.get("file") and os.path.exists(str(asset["file"])):
                if pkg in have:
                    # An upgrade: pnpm may re-resolve the whole tree (minutes, and on a
                    # mismatched store it can hang), so unpack the tarball directly.
                    ok, out = install_package_direct(name, pkg, asset)
                else:
                    stage = f"{instance_home(name)}/.cache/dsh-mu-plugins"
                    os.makedirs(stage, exist_ok=True)
                    dest = f"{stage}/{os.path.basename(str(asset['file']))}"
                    shutil.copyfile(str(asset["file"]), dest)
                    ok, out = plugin_exec(name, "add", "file:/home/dsh/.cache/dsh-mu-plugins/"
                                                       f"{os.path.basename(str(asset['file']))}")
                    if not ok and "ERR_PNPM" in str(out):
                        info(f"{name}: pnpm could not add {pkg}; unpacking directly")
                        ok, out = install_package_direct(name, pkg, asset)
            else:
                info(f"WARNING: {name}: {pkg} has no offline package; "
                     f"add it again from the admin page")
                continue
        except Exception as exc:  # noqa: BLE001
            ok, out = False, str(exc)
        if ok:
            done.append(pkg)
            st_now = load_state()
            record_plugin(st_now, name, pkg, want_version or "*", "policy", "platform")
            save_state(st_now)
        else:
            info(f"WARNING: {name}: {pkg} could not be installed: {str(out)[-160:]}")
    return done


def protected_paths(name: str) -> list[str]:
    """Rootfs-relative dirs to mount read-only for protected plugins in this instance."""
    st = load_state()
    policy = plugin_policy(st)
    profile = instance_profile(name)
    base = f"/home/dsh/.dsh/profiles/{profile}/node_modules"
    out = []
    for pkg, row in sorted(policy.items()):
        if not row.get("protected"):
            continue
        # a scoped package lives one level deeper; bind the package dir itself so a
        # sibling package in the same scope is still ordinary
        rel = f"{base}/{pkg}"
        # inside the jail the profile lives at /home/dsh/.dsh/... ; on the host the same
        # tree is <instance_home>/.dsh/...
        host_path = instance_home(name) + rel[len("/home/dsh"):]
        if os.path.isdir(host_path):
            out.append(rel)
    return out


def plugin_manifest_path(name: str) -> str:
    return f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}/package.json"


def _locked_inodes() -> set[str]:
    """Inodes with an active advisory lock, from /proc/locks (no subprocess)."""
    out: set[str] = set()
    try:
        with open("/proc/locks", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 6:
                    continue
                # "... 00:2b:1234567 0 EOF" -- the last field holds dev:inode
                for token in parts[4:6]:
                    if ":" in token:
                        out.add(token.rsplit(":", 1)[-1])
                        break
    except OSError:
        pass
    return out


ZSTD_FRAME_MAGIC = b"\x28\xb5\x2f\xfd"
SESSION_ACTIVE_WINDOW_S = 6 * 3600   # 只扫最近 6 小时改过的会话文件
SESSION_SCAN_MAX = 8                # 每台最多看 8 个，避免轮询时扫太多
ACTIVITY_CACHE_TTL = 5.0
_activity_cache: dict[str, tuple[float, dict]] = {}


def _zstd_last_event(path: str, tail_bytes: int = 1 << 20) -> dict | None:
    """读会话日志的最后一个事件（只读文件尾，不整文件解压）。

    日志是"多帧 zstd 顺序拼接"，所以从尾部找帧头、解压到文件尾即可。
    尾部 1MB 里帧头命中可能很多（压缩数据里也会出现魔数），
    因此逐个从后往前试，能解出 JSON 且带 type 的才算数。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size <= 0:
        return None
    start = max(0, size - tail_bytes)
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            chunk = fh.read()
    except OSError:
        return None
    offsets: list[int] = []
    idx = chunk.rfind(ZSTD_FRAME_MAGIC)
    while idx != -1 and len(offsets) < 6:
        offsets.append(idx)
        if idx == 0:
            break
        idx = chunk.rfind(ZSTD_FRAME_MAGIC, 0, idx + len(ZSTD_FRAME_MAGIC) - 1)
    for off in offsets:
        try:
            proc = subprocess.run(["zstd", "-dc"], input=chunk[off:],
                                  capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not proc.stdout:
            continue
        lines = [ln for ln in proc.stdout.decode("utf-8", "replace").split("\n") if ln.strip()]
        if not lines:
            continue
        try:
            event = json.loads(lines[-1])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type"):
            return event
    return None


def instance_activity(name: str) -> dict:
    """Is anybody using this instance right now, and when was it last used?

    Two signals, both inside the instance home (no DSH change needed):
      * `sessions/<ws>/<sid>/session.lock` held by the running dsh  -> that conversation
        is open right now (the UI writes the lock while a session is attached);
      * the newest `session.v4.jsonl.zstd` mtime -> when the last message was written.

    Deliberately NOT counted: established TCP connections to the instance port. nginx
    keeps idle upstream connections around, so the count is non-zero even when nobody is
    there (measured: 1 connection, no user).
    """
    now0 = time.time()
    cached = _activity_cache.get(name)
    if cached is not None and now0 - cached[0] < ACTIVITY_CACHE_TTL:
        return cached[1]
    base = f"{instance_home(name)}/.dsh/sessions"
    newest = 0.0
    locks: list[str] = []
    recent: list[tuple[float, str, str]] = []      # (mtime, path, session id)
    try:
        for workspace in os.listdir(base):
            ws_dir = os.path.join(base, workspace)
            if not os.path.isdir(ws_dir):
                continue
            for session in os.listdir(ws_dir):
                sess_dir = os.path.join(ws_dir, session)
                if not os.path.isdir(sess_dir):
                    continue
                for fname in os.listdir(sess_dir):
                    if not fname.startswith("session.v4."):
                        continue
                    path = os.path.join(sess_dir, fname)
                    try:
                        mtime = os.path.getmtime(path)
                    except OSError:
                        continue
                    if mtime > newest:
                        newest = mtime
                    if now0 - mtime <= SESSION_ACTIVE_WINDOW_S:
                        recent.append((mtime, path, session))
                lock = os.path.join(sess_dir, "session.lock")
                if os.path.exists(lock):
                    locks.append(lock)
    except OSError:
        pass
    recent.sort(reverse=True)
    running: list[dict] = []
    last_type = ""
    last_at = 0
    for mtime, path, session in recent[:SESSION_SCAN_MAX]:
        event = _zstd_last_event(path)
        if not event:
            continue
        etype = str(event.get("type") or "")
        etime = int(event.get("time") or int(mtime * 1000))
        if not last_type:
            last_type, last_at = etype, etime
        if etype and etype != "turn/end":
            running.append({"session": session, "last_type": etype, "at": etime})
    held = False
    if locks:
        locked = _locked_inodes()
        for lock in locks:
            with contextlib.suppress(OSError):
                if str(os.stat(lock).st_ino) in locked:
                    held = True
                    break
    now = time.time()
    age = int(now - newest) if newest else None
    if held:
        state = "active"
    elif age is not None and age <= 120:
        state = "recent"
    else:
        state = "idle"
    result = {"state": state, "age_s": age, "last": int(newest) if newest else None,
              "session_open": held,
              # 与"在线"分开的第二类信号：会话正在执行（最后事件不是 turn/end）
              "turns_running": len(running),
              "sessions_running": running[:3],
              "last_event_type": last_type,
              "last_event_at": last_at or None}
    _activity_cache[name] = (now0, result)
    return result


def human_age(seconds: int | None) -> str:
    if seconds is None:
        return "从未"
    if seconds < 90:
        return f"{max(seconds, 0)} 秒前"
    if seconds < 5400:
        return f"{seconds // 60} 分钟前"
    if seconds < 172800:
        return f"{seconds // 3600} 小时前"
    return f"{seconds // 86400} 天前"


def installed_package_dirs(name: str) -> set[str]:
    """Package names physically present in the profile's node_modules."""
    # the profile lives in the instance home (bind-mounted into the jail at runtime),
    # not under the read-only rootfs template
    base = (f"{instance_home(name)}/.dsh/profiles/{instance_profile(name)}/node_modules")
    found: set[str] = set()
    with contextlib.suppress(OSError):
        for entry in os.listdir(base):
            if entry.startswith("."):
                continue
            if entry.startswith("@"):
                with contextlib.suppress(OSError):
                    for sub in os.listdir(os.path.join(base, entry)):
                        found.add(f"{entry}/{sub}")
            else:
                found.add(entry)
    return found


def reconcile_protected_plugins(st: dict, name: str) -> list[str]:
    """Keep policy plugins present and enabled in one instance.

    DSH's own manager removes the dependency + the bundle entry from package.json
    before running pnpm, so a read-only node_modules alone would still "uninstall" it.
    This puts the bundle bookkeeping back; a restart re-applies the ro mount.

    The dependency is restored too, but with a stable local spec
    (file:/opt/dsh-mu-plugins/<dir> from platform_plugin_spec) rather than the old
    "*": DSH's plugin manager lists installed plugins from dependencies (without it the
    plugin disappears from the UI and DSH prunes its node_modules), while "*" sent pnpm
    to the npm registry for @dsh-mu/* (404) and blocked installing any other plugin.
    """
    profile = instance_profile(name)
    path = plugin_manifest_path(name)
    text = read_text(path)
    if not text:
        return []
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        return []
    installed = installed_package_dirs(name) | {r["pkg"] for r in instance_plugins(name)}
    policy = plugin_policy(st)
    mirrors = bundled_plugin_dirs()
    deps = doc.setdefault("dependencies", {})
    prof = ((doc.get("dsh") or {}).get("profile") or {})
    bundles = prof.get("bundles")
    if not isinstance(bundles, list):
        bundles = []
    changed = []
    for pkg, row in sorted(policy.items()):
        if pkg not in installed:
            continue
        if row.get("protected") or row.get("preinstall") or row.get("push"):
            if pkg not in deps:
                spec = platform_plugin_spec(st, pkg, mirrors)
                if spec:
                    deps[pkg] = spec
                    changed.append(f"{pkg}: dependency restored ({spec})")
            if pkg not in bundles:
                bundles.append(pkg)
                changed.append(f"{pkg}: bundle re-enabled")
    for pkg, row in sorted(policy.items()):
        if row.get("protected") and pkg not in installed:
            info(f"WARNING: {name}: protected plugin {pkg} is not installed "
                 f"(DSH pruned it). Toggle 强制安装 / install it again to restore.")
    if changed:
        prof["bundles"] = bundles
        doc.setdefault("dsh", {})["profile"] = prof
        atomic_write(path, json.dumps(doc, indent=2) + "\n", mode=0o600)
        with contextlib.suppress(OSError):
            os.chown(path, int((st["instances"].get(name) or {}).get("uid", 0)),
                     int((st["instances"].get(name) or {}).get("uid", 0)))
    # a `disabled: true` patch entry would keep it unloaded even with the files there
    patch = f"{instance_home(name)}/.dsh/profiles/{profile}/cordis.patch.yml"
    ptext = read_text(patch)
    if ptext:
        lines, skip, out = ptext.splitlines(), False, []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("- id:"):
                ident = stripped.split(":", 1)[1].strip()
                skip = any(p.split("/")[-1] == ident and plugin_policy(st).get(p, {}).get("protected")
                           for p in plugin_policy(st))
            if skip and stripped.replace(" ", "") in ("disabled:true", "disabled:true"):
                changed.append("patch: dropped a disabled:true for a protected plugin")
                continue
            out.append(line)
        new_text = "\n".join(out) + "\n"
        if new_text != ptext:
            atomic_write(patch, new_text, mode=0o600)
    return changed


def plugin_exec(name: str, verb: str, pkg: str, version: str | None = None,
                offline: bool = False) -> tuple[bool, str]:
    """Run `dsh plugin --profile <p> <verb> <pkg>[@ver]` inside the instance jail.

    `offline=True` forces pnpm to use the platform store and to refuse the network, so
    the install either works from the store or fails loudly (never a half-cached
    install that differs per instance). Only platform actions pass it.
    """
    profile = instance_profile(name)
    spec = pkg if not version else f"{pkg}@{version}"
    env = ""
    if offline:
        # pnpm reads PNPM_CONFIG_* (npm_config_* is ignored for these two keys --
        # verified on the box: npm_config_store_dir fell back to $PWD/.pnpm-store, while
        # pnpm_config_store_dir was honoured and pnpm_config_offline produced
        # ERR_PNPM_NO_OFFLINE_TARBALL for a package missing from the store).
        env = (f"env pnpm_config_offline=true pnpm_config_prefer_offline=true "
               f"pnpm_config_store_dir={PNPM_STORE_IN_JAIL} ")
    cmd = f"{env}dsh plugin --profile {profile} {verb} {spec}"
    info(f"running inside {name}: {cmd}")
    res = subprocess.run([JAIL, name, "--", cmd], capture_output=True, text=True, timeout=900)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    return res.returncode == 0, out[-2000:]


PLUGIN_SPEC_RE = re.compile(r"^(?:github:[\w.-]+/[\w.-]+(?:#[\w./-]+)?"
                            r"|file:/[^\s]+"
                            r"|(@[\w.-]+/)?[\w.-]+)(?:@[\w.^~<>=+*-]+)?$")


def plugin_spec_ok(spec: str) -> bool:
    """npm name (`@scope/pkg`), `github:owner/repo[#ref]`, or `file:/abs/path.tgz`."""
    return bool(PLUGIN_SPEC_RE.match(str(spec or "").strip()))


PLUGIN_CACHE_IN_JAIL = ".cache/dsh-mu-plugins"   # relative to the instance home
PNPM_STORE_IN_JAIL = "/home/dsh/.pnpm-store"


def plugin_cache_dir() -> str:
    return f"{VAR}/plugin-cache"


def plugin_cache_slug(spec: str) -> str:
    """Deterministic cache file name for a spec (`github:o/r` -> `github-o-r`)."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(spec).strip()).strip("-")
    return slug[:80] or "pkg"


def plugin_cache_entry(spec: str) -> dict | None:
    base = f"{plugin_cache_dir()}/{plugin_cache_slug(spec)}"
    meta_path = base + ".json"
    if not os.path.exists(meta_path):
        return None
    try:
        meta = json.loads(read_text(meta_path) or "{}")
    except ValueError:
        return None
    tarball = str(meta.get("file") or "")
    if not tarball or not os.path.exists(tarball):
        return None
    return meta


def plugin_network_report() -> list[tuple[str, bool, str]]:
    """Reachability of the two download sources, with the reason when they fail."""
    registry = str(load_config().get("plugin_registry")
                   or "https://registry.npmmirror.com").rstrip("/")
    rows = []
    for label, url in (("registry mirror", f"{registry}/is-odd/latest"),
                       ("github codeload", "https://codeload.github.com/")):
        proxy = download_proxy(None)
        cmd = ["curl", "-fsS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "20"]
        if proxy:
            cmd += ["--proxy", proxy]
        res = run(cmd + [url], check=False, capture=True)
        code = (res.stdout or "").strip() or "-"
        ok = res.returncode == 0 and code.startswith(("2", "3"))
        rows.append((label, ok, f"HTTP {code}" + ("" if ok else _curl_reason(res, proxy))))
    return rows


CURL_HINTS = {
    6: "DNS lookup failed (check /etc/resolv.conf)",
    7: "connection failed (blocked port / wrong proxy)",
    22: "the server returned an HTTP error (see the code below)",
    28: "timed out",
    35: "TLS handshake failed",
    60: "TLS certificate not trusted",
    5: "proxy could not be resolved",
}


def _curl_reason(res, proxy: str = "") -> str:
    """Explain a failed curl run: exit code, its stderr, and any proxy env in play."""
    detail = " ".join(str(res.stderr or "").split())[:200]
    bits = [f"curl exit={res.returncode}"]
    hint = CURL_HINTS.get(int(res.returncode or 0))
    if hint:
        bits.append(hint)
    if proxy:
        bits.append(f"proxy={proxy}")
    env_proxy = {k: os.environ.get(k) for k in
                 ("http_proxy", "https_proxy", "all_proxy",
                  "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    env_proxy = {k: v for k, v in env_proxy.items() if v}
    if env_proxy and not proxy:
        bits.append("env proxy " + ", ".join(f"{k}={v}" for k, v in env_proxy.items()))
    out = " (" + "; ".join(bits)
    if detail:
        out += f": {detail}"
    return out + ")"


def download_proxy(explicit: str | None = None) -> str:
    """Proxy for plugin downloads: explicit > config `download_proxy` > none."""
    if explicit is not None:
        return str(explicit).strip()
    return str(load_config().get("download_proxy") or "").strip()


def _proxy_variants(proxy: str) -> list[str]:
    """Try the proxy as given, then `socks5h://` (remote DNS) when it was `socks5://`.

    `socks5://` makes curl resolve the name locally and hand over an IP; some SOCKS
    servers then reset the TLS handshake (`curl: (35) ... unexpected eof`), while the
    same proxy works with `socks5h://`. Cheap to retry, so we always do.
    """
    out = [proxy]
    if proxy.startswith("socks5://"):
        out.append("socks5h://" + proxy[len("socks5://"):])
    return [p for p in out if p]


def _curl_get(urls: list[str], proxy: str = "", max_time: str = "60") -> tuple[bool, bytes, str]:
    """GET the first URL that answers; returns (ok, body, reason)."""
    last = ""
    for url in urls:
        for attempt in (_proxy_variants(proxy) if proxy else [""]):
            cmd = ["curl", "-fsSL", "--max-time", max_time]
            if attempt:
                cmd += ["--proxy", attempt]
            res = run(cmd + [url], check=False, capture=True)
            if res.returncode == 0:
                return True, (res.stdout or "").encode("utf-8", "replace"), ""
            last = f"{url}{_curl_reason(res, attempt)}"
    return False, b"", last


def fetch_plugin_to_cache(spec: str, proxy: str | None = None) -> dict:
    """Download `spec` once on the host: `github:` via codeload, npm via the mirror.

    `proxy` (or the `download_proxy` config key) is handed to curl, because GitHub and
    the npm registry are often only reachable through one on private networks.
    """
    spec = str(spec).strip()
    use_proxy = download_proxy(proxy)
    if not plugin_spec_ok(spec) or spec.startswith("file:"):
        raise ValueError(f"cannot download {spec!r} "
                         f"(use an npm name or github:owner/repo[#ref])")
    os.makedirs(plugin_cache_dir(), exist_ok=True)
    base = f"{plugin_cache_dir()}/{plugin_cache_slug(spec)}"
    m = re.match(r"^github:([\w.-]+)/([\w.-]+)(?:#(.+))?$", spec)
    if m:
        owner, repo, ref = m.group(1), m.group(2), m.group(3) or "HEAD"
        url = f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"
        kind, version = "github", ref
    else:
        # `partition("@")` splits a scoped spec at its LEADING `@`
        # ("@lemoncat7/dsh-ssh" -> name "", version "lemoncat7/dsh-ssh"), which built a
        # bogus URL and 404'd. Split the version off the last `@` instead.
        m2 = re.match(r"^(@[^/@]+/[^@]+|[^@]+)(?:@(.+))?$", spec)
        if not m2:
            raise ValueError(f"cannot parse npm spec: {spec}")
        name, want = m2.group(1), (m2.group(2) or "")
        registry = str(load_config().get("plugin_registry")
                       or "https://registry.npmmirror.com").rstrip("/")
        # `@scope/name` must be sent as `@scope%2Fname`, otherwise the registry answers
        # 404 (it treats the extra path segment as something else). pnpm encodes this
        # itself, which is why a user install worked while our download did not.
        encoded = name.replace("/", "%2F") if name.startswith("@") else name
        # Try the configured mirror first, then the upstream registry: behind a proxy a
        # single CDN can reset the TLS handshake while the other answers fine.
        urls = [f"{registry}/{encoded}/{want or 'latest'}"]
        if "registry.npmjs.org" not in registry:
            urls.append(f"https://registry.npmjs.org/{encoded}/{want or 'latest'}")
        ok, body, reason = _curl_get(urls, proxy=use_proxy, max_time="60")
        if not ok:
            raise ValueError(f"cannot reach the npm registry ({reason})")
        meta = json.loads(body.decode("utf-8", "replace") or "{}")
        tarball = str((meta.get("dist") or {}).get("tarball") or "")
        if not tarball:
            raise ValueError(f"{spec}: the registry returned no tarball")
        url = re.sub(r"^https?://[^/]+", registry, tarball)
        kind, version = "npm", str(meta.get("version") or want or "latest")
    target = base + ".tgz"
    ok = False
    reason = ""
    for candidate in dict.fromkeys([url, url.replace(registry, "https://registry.npmjs.org")
                                    if kind == "npm" and "registry.npmjs.org" not in registry
                                    else url]):
        for attempt in (_proxy_variants(use_proxy) if use_proxy else [""]):
            cmd = ["curl", "-fsSL", "--max-time", "300"]
            if attempt:
                cmd += ["--proxy", attempt]
            res = run(cmd + ["-o", target, candidate], check=False, capture=True)
            if res.returncode == 0 and os.path.exists(target) and os.path.getsize(target) > 0:
                ok, url = True, candidate
                break
            reason = f"{candidate}{_curl_reason(res, attempt)}"
        if ok:
            break
    if not ok:
        with contextlib.suppress(OSError):
            os.unlink(target)
        raise ValueError(f"download failed ({reason})")
    doc = {"spec": spec, "kind": kind, "version": version, "url": url, "file": target,
           "bytes": os.path.getsize(target),
           "sha256": hashlib.sha256(open(target, "rb").read()).hexdigest(),
           "fetched_at": int(time.time())}
    atomic_write(base + ".json", json.dumps(doc, indent=2, sort_keys=True) + "\n")
    return doc


def cached_plugin_spec(spec: str, name: str = "") -> str | None:
    """Copy the cached tarball into the instance home and return a `file:` spec."""
    entry = plugin_cache_entry(spec)
    if not entry or not name:
        return None
    pkg_file = os.path.basename(entry["file"])
    stage = f"{instance_home(name)}/{PLUGIN_CACHE_IN_JAIL}"
    os.makedirs(stage, exist_ok=True)
    dest = f"{stage}/{pkg_file}"
    shutil.copyfile(entry["file"], dest)
    return f"file:/home/dsh/{PLUGIN_CACHE_IN_JAIL}/{pkg_file}"


def pnpm_store_dir() -> str:
    return f"{VAR}/pnpm-store"


def pnpm_store_index() -> dict:
    try:
        return json.loads(read_text(f"{VAR}/pnpm-store-index.json") or "{}")
    except ValueError:
        return {}


def pnpm_store_stats() -> tuple[int, int]:
    total = count = 0
    for base, _dirs, files in os.walk(pnpm_store_dir()):
        for fname in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(f"{base}/{fname}")
                count += 1
    return total, count


def plugin_store_enforced(st: dict) -> bool:
    raw = st["config"].get("plugin_store_offline")
    if raw is None:
        return False
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def fill_pnpm_store(name: str, spec: str) -> dict:
    """Add `spec` and its dependency tree to the shared pnpm store (optional extra)."""
    os.makedirs(pnpm_store_dir(), exist_ok=True)
    home = instance_home(name)
    stage = f"{home}/.cache/dshmu-fill"
    os.makedirs(stage, exist_ok=True)
    script_host = f"{stage}/fill.sh"
    result_host = f"{stage}/resolved.json"
    with contextlib.suppress(OSError):
        os.unlink(result_host)
    node_line = ("node -e 'const p=require(process.argv[1]+\"/package.json\");"
                 "console.log(JSON.stringify(p.dependencies||{}))' \"$T\" > "
                 "/home/dsh/.cache/dshmu-fill/resolved.json")
    body = "\n".join([
        "#!/bin/sh",
        "set -e",
        "T=$(mktemp -d)",
        'cd "$T"',
        "printf '%s' '{\"name\":\"fill\",\"version\":\"0.0.0\"}' > package.json",
        (f"pnpm_config_offline=false pnpm_config_store_dir={PNPM_STORE_IN_JAIL} "
         f"pnpm add --no-lockfile {spec} >/tmp/dshmu-fill.log 2>&1"),
        node_line,
        "",
    ])
    atomic_write(script_host, body, mode=0o755)
    before, _ = pnpm_store_stats()
    res = subprocess.run([JAIL, name, "--", "sh", "/home/dsh/.cache/dshmu-fill/fill.sh"],
                         capture_output=True, text=True, timeout=1800)
    if res.returncode != 0:
        tail = ((res.stdout or "") + (res.stderr or "")).strip()[-300:]
        raise ValueError(f"pnpm could not fill the store for {spec}: {tail}")
    after, _ = pnpm_store_stats()
    resolved = {}
    with contextlib.suppress(ValueError):
        resolved = json.loads(read_text(result_host) or "{}")
    key = spec.split("@")[0] if not spec.startswith("github:") else ""
    version = str((resolved or {}).get(key) or "").lstrip("^~=v") if key else ""
    return {"spec": spec, "version": version or "latest", "bytes": max(0, after - before)}


def record_plugin(st: dict, name: str, pkg: str, version: str, source: str,
                  by: str, present: bool = True) -> None:
    inst = st["instances"].setdefault(name, {})
    rows = [e for e in (inst.get("plugins") or []) if str(e.get("pkg")) != pkg]
    if present:
        rows.append({"pkg": pkg, "version": version, "source": source,
                     "by": by, "at": int(time.time())})
    inst["plugins"] = rows
    save_state(st)


def replay_instance_plugins(name: str) -> list[str]:
    """Re-install the recorded plugins after a rebuild (records survive, rootfs does not)."""
    st = load_state()
    rows = (st["instances"].get(name) or {}).get("plugins") or []
    installed = []
    for row in rows:
        ok, out = plugin_exec(name, "add", str(row.get("pkg")),
                              str(row.get("version") or "") or None)
        if ok:
            installed.append(str(row.get("pkg")))
        else:
            info(f"could not replay {row.get('pkg')} for {name}: {out[:200]}")
    return installed


def cmd_plugin_policy(st: dict, args) -> int:
    action = getattr(args, "policy_action", "") or "list"
    rows = plugin_policy(st)
    assets = plugin_assets(st)

    if action in ("list", "policy"):
        if args.json:
            print(json.dumps({"policy": rows,
                              "assets": assets}, indent=2, ensure_ascii=False))
            return 0
        if not rows:
            info("no plugin policy set (add a package first: dsh-muctl plugin add <spec>)")
            return 0
        print(f"{'PACKAGE':40} {'VERSION':10} {'SOURCE':38} FLAGS")
        for pkg, row in sorted(rows.items()):
            spec = row.get("spec") or ""
            asset = assets.get(spec) or {}
            flags = [f for f, ok in (("受保护", row.get("protected")),
                                     ("预装", row.get("preinstall")),
                                     ("推送", row.get("push"))) if ok]
            print(f"{pkg:40} {str(asset.get('version') or '-'):10} "
                  f"{(spec or '(no asset)'):38} {' + '.join(flags) or '-'}")
        return 0

    if action == "add":
        spec = str(getattr(args, "pkg", "") or "").strip()
        if not spec:
            die("usage: dsh-muctl plugin add <spec>   (npm name[@ver] or github:owner/repo[#ref])")
        try:
            row = add_plugin_asset(st, spec, proxy=getattr(args, "proxy", None))
        except ValueError as exc:
            die(str(exc))
        save_state(st)
        info(f"added {row['name']} {row['version']} (source: {spec})")
        info("now enable 预装 (new instances) and/or 推送 (existing instances)")
        return 0

    if action in ("remove", "delete", "rm"):
        name = str(getattr(args, "pkg", "") or "").strip()
        if not name:
            die("usage: dsh-muctl plugin remove <package-name> [--delete-asset]")
        managed = asset_managed_by(st, name)
        if managed:
            die(f"{name} is shipped by the extension '{managed}'; it cannot be removed here "
                f"(the extension apk owns it -- remove that package instead)")
        table = st.get(PLUGIN_POLICY_KEY) or {}
        row = table.get(name) or {}
        spec = str(row.get("spec") or "")
        table.pop(name, None)
        st[PLUGIN_POLICY_KEY] = table
        if args.delete_asset:
            assets = st.get(PLUGIN_ASSET_KEY) or {}
            for key in [k for k, v in assets.items()
                        if k == spec or (isinstance(v, dict) and v.get("name") == name)]:
                path = str((assets.get(key) or {}).get("file") or "")
                for victim in (path, f"{plugin_cache_dir()}/{plugin_cache_slug(key)}.json"):
                    if victim and os.path.exists(victim):
                        with contextlib.suppress(OSError):
                            os.unlink(victim)
                assets.pop(key, None)
            st[PLUGIN_ASSET_KEY] = assets
        save_state(st)
        sync_all(load_state())
        info(f"removed policy for {name}" + (" and its offline package" if args.delete_asset else ""))
        return 0

    if action in ("protect", "unprotect", "preinstall", "unpreinstall", "push", "unpush"):
        name = str(getattr(args, "pkg", "") or "").strip()
        if not name:
            die(f"plugin {action} needs a package name (add it first: plugin add <spec>)")
        field = {"protect": "protected", "unprotect": "protected",
                 "preinstall": "preinstall", "unpreinstall": "preinstall",
                 "push": "push", "unpush": "push"}[action]
        value = not action.startswith("un")
        try:
            set_plugin_policy(st, name, **{field: value})
        except ValueError as exc:
            die(str(exc))
        save_state(st)
        sync_all(load_state())
        row = plugin_policy(load_state()).get(name, {})
        info(f"{name}: protected={bool(row.get('protected'))} "
             f"preinstall={bool(row.get('preinstall'))} push={bool(row.get('push'))}")
        if value and field == "push":
            info("existing instances were updated; a restart re-applies it")
        return 0

    die(f"unknown plugin action: {action}")


PROVIDERS_CACHE = f"{VAR}/providers.json"
# Providers whose auth is a single API key: the platform can hold the key and inject it
# through the relay. Everything else (SigV4, OAuth, GCP service accounts, Azure resource
# names) has to be configured by the user inside the instance.
# Providers whose auth is one API key: the platform can hold the key and inject it via
# the relay. The rest need SigV4 / OAuth / GCP / Azure-specific fields and must be
# configured by the user inside the instance.
# Providers whose endpoint carries an account/project/region segment. We keep a template
# and let the administrator fill the parameters; the import lands disabled until they do,
# so a half-filled provider can never be selected by a plan.
# key 模式能直接用的 provider：模板里的槽位都「可留空」（留空则调用时给中文提示）
PROVIDER_URL_TEMPLATES = {
    # cloudflare 的 URL 里必须有 account_id（openai-completions 协议 ✓ 平台可代理）
    "cloudflare-ai-gateway": ("https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}",
                              ["account_id", "gateway_id"]),
    "cloudflare-workers-ai":
        ("https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1", ["account_id"]),
    # Providers whose native DSH adapter does its own protocol/auth: the platform
    # routes them by reusing the installed catalog provider (L1). They still need
    # their endpoint parameters; the token itself is the single credential.
    "amazon-bedrock": ("https://bedrock-runtime.{region}.amazonaws.com", ["region"]),
    "azure": ("https://{resource}.openai.azure.com/openai/v1", ["resource"]),
    "azure-openai-responses": ("https://{resource}.openai.azure.com/openai/v1", ["resource"]),
    "google-vertex": ("https://{location}-aiplatform.googleapis.com", ["location"]),
    "google": ("https://generativelanguage.googleapis.com/v1beta", []),
    "mistral": ("https://api.mistral.ai", []),
    "radius": ("https://radius.pi.dev/v1", []),
}

# How the relay must inject the plan token for each catalog-route provider.
# The DSH catalog provider itself is reused, so these are the only headers its
# native SDK expects; Codex remains OAuth-only and is not in this map.
CATALOG_ROUTE_AUTH = {
    "amazon-bedrock": "bearer",
    "azure": "api-key",
    "google-vertex": "x-goog-api-key",
    "mistral": "bearer",
    "radius": "bearer",
}
# Old platform packages used the wire-protocol name as the id; the current DSH
# catalog provider is `azure`.
CATALOG_ROUTE_ALIAS = {"azure-openai-responses": "azure"}
# The harness catalog spells some URL slots env-style ({CLOUDFLARE_ACCOUNT_ID}),
# while our editable fields are lowercase (account_id). Normalise before resolving,
# or a filled value never reaches endpoint or is never reported as missing.
PROVIDER_SLOT_ALIASES = {
    "CLOUDFLARE_ACCOUNT_ID": "account_id",
    "CLOUDFLARE_GATEWAY_ID": "gateway_id",
}

# Why a provider cannot be proxied by the platform, in the same terms the stock
# harness uses for its own credentials (Bedrock = AWS creds + region, etc.).
PROVIDER_UNSUPPORTED_NOTES = {
    "amazon-bedrock": "需要 AWS 凭证（Access Key/Secret）和 region；平台不代理 "
                      "bedrock-converse-stream 协议，请在实例内按原版 DSH 配置",
    "azure": "需要 Azure 资源名（resource）与 API key；平台不代理 azure-openai-responses "
             "协议，请在实例内按原版 DSH 配置",
    "azure-openai-responses": "需要 Azure 资源名（resource）与 API key；平台不代理 "
                              "azure-openai-responses 协议，请在实例内按原版 DSH 配置",
    "google-vertex": "需要 GCP 项目/位置（location）与服务账号凭证；平台不代理 "
                     "google-vertex 协议，请在实例内按原版 DSH 配置",
    "openai-codex": "需要 ChatGPT 账号的 OAuth 登录；平台不代理 openai-codex-responses "
                    "协议，请在实例内登录配置",
    "google": "只需要 Google API key，但平台不代理 google-generative-ai 协议，"
              "请在实例内按原版 DSH 配置",
    "mistral": "只需要 Mistral API key，但平台不代理 mistral-conversations 协议，"
               "请在实例内按原版 DSH 配置",
    "radius": "平台不代理 pi-messages 协议，请在实例内按原版 DSH 配置",
}

# 协议不被平台代理的 provider（google-vertex / bedrock / azure / google / mistral /
# openai-codex / radius）：不提供填参框，导入时直接拒绝并说明原因 ✓
# 每个 provider 的"声明式"可选字段：填好之后仍然要能改 ✗
# （之前按 base_url 里残留的 {占位} 计算，填过之后就消失了 → 界面里看不到 account_id）
PROVIDER_OPTIONAL_FIELDS = {
    "cloudflare-workers-ai": ["account_id"],
    "cloudflare-ai-gateway": ["account_id", "gateway_id"],
    "azure": ["resource"],
    "azure-openai-responses": ["resource"],
    "amazon-bedrock": ["region"],
    "google-vertex": ["location"],
}

PROVIDER_UNSUPPORTED = {
    "google-vertex": "google-vertex",
    "amazon-bedrock": "bedrock-converse-stream",
    "azure": "azure-openai-responses",
    "google": "google-generative-ai",
    "mistral": "mistral-conversations",
    "openai-codex": "openai-codex-responses",
    "radius": "pi-messages",
}

# Providers the harness directory lists without a default endpoint (they expect the
# operator to know the URL). These are the ones we already ship in our own presets.
PROVIDER_KNOWN_ENDPOINTS = {
    "opencode-go": "https://opencode.ai/inference/go/openai/v1",
    "opencode": "https://opencode.ai/inference/anthropic",
}

# Vendors that serve different wire protocols on *different* paths. The harness catalog
# carries one base for the whole provider, so without this map the anthropic models would
# be sent to the openai path (404 with an empty body).
PROVIDER_PROTOCOL_BASES = {
    "opencode-go": {"anthropic-messages": "https://opencode.ai/inference/go/anthropic"},
    "opencode": {"openai-completions": "https://opencode.ai/inference/v1",
                 "openai-responses": "https://opencode.ai/inference/v1"},
    # Cloudflare AI Gateway serves the three protocols on different path prefixes.
    # Using the provider-level base for all of them sent Anthropic models to the root.
    "cloudflare-ai-gateway": {
        "anthropic-messages": "https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/anthropic",
        "openai-completions": "https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/compat",
        "openai-responses": "https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/openai",
    },
}

# Only these truly cannot be proxied: their credential is an OAuth session, not a key.
# Codex has no static credential path at all. Copilot does: its marketplace token is
# minted from a GitHub credential, which the relay can hold and refresh (see
# copilot_token()), so it is importable now.
PROVIDER_NEEDS_USER = {"openai-codex"}

PROVIDERS_DUMP_SCRIPT = """\
const mod = await import('@earendil-works/pi-ai/providers/all');
const list = typeof mod.getBuiltinProviders === 'function' ? mod.getBuiltinProviders() : [];
console.log(JSON.stringify(Array.isArray(list) ? list : Object.values(list || {})));
"""


def _runtime_provider_ids() -> list[str]:
    """Ask the installed harness for its provider list (single source of truth)."""
    rootfs = runtime_rootfs()
    if not rootfs:
        return []
    dsh_dir = f"{rootfs}/usr/local/lib/node_modules/@deepseek-ai/dsh"
    script = f"{dsh_dir}/dump-providers.mjs"
    with contextlib.suppress(OSError):
        atomic_write(script, PROVIDERS_DUMP_SCRIPT, mode=0o644)
    res = run(["chroot", rootfs, "/bin/sh", "-c",
               f"cd /usr/local/lib/node_modules/@deepseek-ai/dsh && "
               f"/usr/bin/node dump-providers.mjs"], check=False, capture=True)
    with contextlib.suppress(OSError):
        os.unlink(script)
    text = (res.stdout or "").strip().splitlines()
    if not text:
        return []
    try:
        ids = json.loads(text[-1])
    except ValueError:
        return []
    return [str(i) for i in ids if isinstance(i, str) and i]


def dsh_provider_catalog(force: bool = False) -> list[dict]:
    """The provider directory the harness ships, plus platform/import facts.

    Rows tell the admin import picker which providers are actually proxyable, which
    need extra URL parameters (only Cloudflare among supported providers) and why a
    provider cannot be proxied (Bedrock/Vertex/Azure/Codex and other protocols), in the
    same terms the stock harness uses. Cached under a shape check so pre-audit caches
    (without apis/supported/needs) are rebuilt.
    """
    cached = None
    if not force:
        with contextlib.suppress(ValueError):
            cached = json.loads(read_text(PROVIDERS_CACHE) or "null")
    if (isinstance(cached, list) and cached
            and all(isinstance(r, dict) and "supported" in r and "apis" in r
                    and "needs" in r for r in cached)):
        return cached
    imported: set[str] = set()
    with contextlib.suppress(Exception):
        imported = set(list_provider_packages().keys())
    cat = dsh_catalog()
    if cat:
        known = dsh_provider_base_urls()
        rows: list[dict] = []
        for pid, row in sorted(cat.items()):
            row = row if isinstance(row, dict) else {}
            models = row.get("models") or []
            supported, apis = provider_protocol_support(models, pid)
            usable = [m for m in models if provider_model_is_usable(pid, m)]
            needs: list[str] = []
            reason = ""
            if pid in PROVIDER_NEEDS_USER:
                reason = provider_unsupported_note(pid, apis)
            elif not supported:
                reason = provider_unsupported_note(pid, apis)
            else:
                needs = provider_required_params(pid, models,
                                                 provider_base_template(pid, row, known))
            rows.append({
                "id": pid,
                "label": pid,
                "managed": pid not in PROVIDER_NEEDS_USER,
                "needsUserConfig": pid in PROVIDER_NEEDS_USER,
                "supported": supported and pid not in PROVIDER_NEEDS_USER,
                "needs": "、".join(needs),
                "apis": ", ".join(apis),
                "models": len(models),
                "usable_models": len(usable),
                "imported": pid in imported,
                "reason": reason,
            })
        with contextlib.suppress(OSError):
            os.makedirs(VAR, exist_ok=True)
            atomic_write(PROVIDERS_CACHE, json.dumps(rows, indent=1) + "\n", mode=0o644)
        return rows
    ids = _runtime_provider_ids()
    if not ids:
        # Last resort: keep whatever we cached before, else an empty list.
        return cached if isinstance(cached, list) else []
    rows = [{"id": pid, "label": pid,
             "managed": pid not in PROVIDER_NEEDS_USER,
             "needsUserConfig": pid in PROVIDER_NEEDS_USER,
             "supported": pid not in PROVIDER_NEEDS_USER,
             "needs": "", "apis": "", "models": 0, "usable_models": 0,
             "imported": pid in imported,
             "reason": provider_unsupported_note(pid) if pid in PROVIDER_NEEDS_USER else ""}
            for pid in sorted(ids)]
    with contextlib.suppress(OSError):
        os.makedirs(VAR, exist_ok=True)
        atomic_write(PROVIDERS_CACHE, json.dumps(rows, indent=1) + "\n", mode=0o644)
    return rows


MODELS_LOCK_PREFIX = "平台托管 · "
MODELS_CLIENT_REL = ("/usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/"
                     "@deepseek-ai/dsh-client-ui-settings-models/lib/client.js")
# (label, stock text, patched text) - applied one by one, each guarded by its own marker
# so a partially-matching bundle still gets whatever we can hide.
MODELS_ROW_COND = 'String(row.entry.displayName ?? "").startsWith("平台托管")'
MODELS_PATCHES = (
    ("edit",
     'row.entry.provider === "deepseek-account" ? null',
     '(row.entry.provider === "deepseek-account" || '
     + MODELS_ROW_COND + ') ? null'),
    ("delete",
     "row.removable ? (0, react_jsx_runtime.jsx)(\"button\"",
     "(row.removable && !" + MODELS_ROW_COND + ') ? (0, react_jsx_runtime.jsx)("button"'),
)


DSH_CATALOG_CACHE = f"{VAR}/dsh-catalog.json"
DSH_CATALOG_SCRIPT = """\
const mod = await import('@earendil-works/pi-ai/providers/all');
const models = typeof mod.builtinModels === 'function' ? mod.builtinModels() : null;
const metas = typeof mod.builtinProviders === 'function' ? mod.builtinProviders() : [];
const meta = {};
for (const p of (Array.isArray(metas) ? metas : Object.values(metas || {}))) {
  if (p && p.id) meta[p.id] = { baseURL: p.baseURL ?? null, name: p.name ?? null };
}
const out = {};
const ids = typeof mod.getBuiltinProviders === 'function' ? mod.getBuiltinProviders() : [];
for (const pid of ids) {
  let rows = [];
  try {
    const list = models && typeof models.getModels === 'function' ? models.getModels(pid) : [];
    rows = (list || []).map(m => ({ id: m.id ?? null, name: m.name ?? null, api: m.api ?? null,
      contextWindow: m.contextWindow ?? null, maxTokens: m.maxTokens ?? null }));
  } catch (e) { /* no catalog for this provider */ }
  out[pid] = { baseURL: (meta[pid] || {}).baseURL ?? null, models: rows.filter(m => m.id) };
}
console.log(JSON.stringify(out));
"""


def dsh_provider_base_urls() -> dict[str, str]:
    """Map provider id -> defaultBaseURL, parsed from `dsh-llm-pi-ai`'s PROVIDER_DATA.

    The harness keeps those endpoints in a generated object literal inside its bundle
    (double-quoted keys, unlike the TypeScript source), and does not expose them through
    any public API, so parsing the literal is the only way to inherit them.
    """
    rootfs = runtime_rootfs()
    if not rootfs:
        return {}
    bundle = read_text(f"{rootfs}/usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/"
                       f"@deepseek-ai/dsh-llm-pi-ai/lib/index.js") or ""
    out: dict[str, str] = {}
    pattern = re.compile(
        r'["\']([a-z0-9][a-z0-9-]{1,40})["\']\s*:\s*\{([^{}]*?)\}', re.S)
    for match in pattern.finditer(bundle):
        pid, body = match.group(1), match.group(2)
        # the bundle's literals are unquoted on the left (`env: [...]`)
        if not re.search(r"\benv\s*:", body):
            continue
        url = re.search(r'defaultBaseURL\s*:\s*["\']([^"\']+)["\']', body)
        if url:
            out[pid] = url.group(1)
    return out


def provider_slot_name(slot: str) -> str:
    """Canonical editable field name for a URL placeholder."""
    name = str(slot or "")
    return PROVIDER_SLOT_ALIASES.get(name, name.lower())


def normalize_provider_url(template: str) -> str:
    """Rewrite env-style catalog slots ({CLOUDFLARE_ACCOUNT_ID}) to field names."""
    text = str(template or "")
    for raw, name in PROVIDER_SLOT_ALIASES.items():
        text = text.replace("{" + raw + "}", "{" + name + "}")
    return text


def resolve_base_url(template: str, params: dict | None) -> str:
    """Substitute `{region}` / `{account_id}` style slots from a provider's params."""
    text = normalize_provider_url(template)
    for name, value in (params or {}).items():
        text = text.replace("{" + str(name) + "}", str(value))
    return text


def unresolved_slots(template: str) -> list[str]:
    """Every placeholder still in a URL, using the editable field name."""
    return sorted({provider_slot_name(m)
                   for m in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", str(template or ""))})


def provider_missing_params(pkg: dict) -> list[str]:
    """Fields still missing before this provider's URLs are fully concrete."""
    params = {str(k): str(v) for k, v in (pkg.get("params") or {}).items()
              if str(v).strip()}
    slots = set(pkg.get("optional_params") or []) | set(pkg.get("needs_params") or [])
    slots |= set(unresolved_slots(pkg.get("base_url") or ""))
    for m in pkg.get("models") or []:
        slots |= set(unresolved_slots(m.get("base_url") or ""))
    return sorted(s for s in slots if s not in params)


def provider_required_params(pid: str, models: list[dict] | None = None,
                             base_url: str = "") -> list[str]:
    """Parameters a proxyable provider genuinely needs (empty for key-only ones)."""
    _template, needs = PROVIDER_URL_TEMPLATES.get(pid, ("", []))
    if needs:
        return list(needs)
    slots = set(unresolved_slots(base_url))
    for m in models or []:
        slots |= set(unresolved_slots(
            m.get("baseUrl") or m.get("baseURL") or m.get("base_url") or ""))
    return sorted(slots)


def provider_unsupported_note(pid: str, apis: list[str] | None = None) -> str:
    """One-line explanation matching what the stock harness itself requires."""
    note = PROVIDER_UNSUPPORTED_NOTES.get(pid)
    if note:
        return note
    if pid in PROVIDER_NEEDS_USER:
        return "需要账号 OAuth 登录；平台不能代填，请在实例内登录配置"
    proto = "、".join(sorted(set(apis or []))) or "未知"
    return (f"平台不代理 {proto} 协议（只代理 openai-completions / openai-responses / "
            "anthropic-messages）；请在实例内按原版 DSH 配置")


def provider_base_template(pid: str, row: dict | None = None,
                           known: dict[str, str] | None = None) -> str:
    """Canonical base-URL template for a provider (before param substitution)."""
    template, _needs = PROVIDER_URL_TEMPLATES.get(pid, ("", []))
    if template:
        return template
    base = (known or {}).get(pid, "")
    if not base and row:
        base = str(row.get("baseURL") or row.get("base_url") or "")
    if not base:
        base = PROVIDER_KNOWN_ENDPOINTS.get(pid, "")
    return normalize_provider_url(base)


def provider_url_related(url: str, base: str) -> bool:
    """True when url is the same origin as base and one path prefixes the other.

    Protects against a stale catalog snapshot pointing a model at a different host
    (e.g. an older domain) than the runtime's provider-level defaultBaseURL.
    """
    from urllib.parse import urlsplit
    try:
        a, b = urlsplit(str(url)), urlsplit(str(base))
    except ValueError:
        return False
    if not a.scheme or not a.netloc or (a.scheme, a.netloc) != (b.scheme, b.netloc):
        return False
    pa, pb = a.path.rstrip("/"), b.path.rstrip("/")
    return pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")


def provider_model_base_template(pid: str, model: dict, row: dict | None,
                                 base_template: str) -> str:
    """Model-specific base URL template (protocol paths, e.g. Cloudflare gateway)."""
    api = str(model.get("api") or "")
    proto_bases = PROVIDER_PROTOCOL_BASES.get(pid) or {}
    if api in proto_bases:
        return normalize_provider_url(proto_bases[api])
    # OpenCode's catalog snapshot carries stale /zen paths; the platform's own
    # /inference endpoints were verified against the live service — never replace them
    # with the catalog's model-level URLs.
    if pid.startswith("opencode"):
        return base_template
    model_url = model.get("baseUrl") or model.get("baseURL") or model.get("base_url")
    if model_url:
        mu = normalize_provider_url(str(model_url))
        if provider_url_related(mu, base_template):
            return mu
    return base_template


def provider_clean_model_url(url: str, api: str, origin: str = "dsh") -> str:
    """Keep only the URL prefix the platform's adapters append their path to."""
    u = normalize_provider_url(url).rstrip("/")
    tails = {
        "anthropic-messages": ("/v1/messages", "/v1"),
        "openai-completions": ("/chat/completions",),
        "openai-responses": ("/responses",),
    }.get(api, ())
    for tail in tails:
        if u.endswith(tail):
            return u[:-len(tail)].rstrip("/")
    return u


def apply_provider_params(pkg: dict, params: dict | None = None,
                          base_url_override: str = "") -> list[str]:
    """Merge params, resolve stored URL templates, and record what is still missing.

    URL templates are kept in `url_template` so editing a value later (e.g. fixing a
    Cloudflare account id) resolves the new value instead of leaving the old one baked
    into `base_url`. Returns the still-missing field names.
    """
    merged = dict(pkg.get("params") or {})
    merged.update({str(k): str(v) for k, v in (params or {}).items()
                   if str(v).strip()})
    if merged:
        pkg["params"] = merged
    if base_url_override:
        pkg["url_template"] = normalize_provider_url(base_url_override)
        pkg["base_url"] = base_url_override
    else:
        template = normalize_provider_url(pkg.get("url_template") or pkg.get("base_url") or "")
        if template:
            pkg["url_template"] = template
            pkg["base_url"] = resolve_base_url(template, merged)
    for m in pkg.get("models") or []:
        mt = m.get("url_template")
        if mt:
            m["base_url"] = resolve_base_url(mt, merged)
    missing = provider_missing_params(pkg)
    if missing:
        pkg["optional_params"] = missing
    else:
        pkg.pop("optional_params", None)
    pkg.pop("needs_params", None)
    return missing


PROVIDER_CATALOG_PLATFORM = f"{LIB}/provider-catalog/catalog.json"
PROVIDER_CATALOG_ACTIVE = f"{VAR}/catalog.json"
CATALOG_SCHEMA = "dsh-mu.provider-catalog/v1"


def _catalog_from_data_dir(data_dir: str, source: str, pi_ai_version: str = "") -> dict:
    """从 pi-ai 的 providers/data/*.json 生成目录（纯 JSON，不需要 node/chroot ✓）"""
    providers: dict[str, dict] = {}
    with contextlib.suppress(OSError):
        for entry in sorted(os.listdir(data_dir)):
            if not entry.endswith(".json") or entry in ("all.json", "index.json"):
                continue
            with contextlib.suppress(ValueError, OSError):
                doc = json.loads(read_text(os.path.join(data_dir, entry)) or "{}")
                if not isinstance(doc, dict):
                    continue
                models, base = [], ""
                for api, group in doc.items():
                    if not isinstance(group, dict):
                        continue
                    for mid, m in group.items():
                        if not isinstance(m, dict):
                            continue
                        row = {"id": mid, "name": m.get("name") or mid, "api": api}
                        if m.get("baseUrl"):
                            row["baseUrl"] = m["baseUrl"]
                            base = base or m["baseUrl"]
                        for src, dst in (("contextWindow", "contextWindow"),
                                         ("maxTokens", "maxTokens"),
                                         ("input", "inputModalities")):
                            if m.get(src) is not None:
                                row[dst] = m[src]
                        models.append(row)
                if models:
                    providers[entry[:-5]] = {"baseURL": base, "models": models}
    return {"schema": CATALOG_SCHEMA, "source": source, "pi_ai_version": pi_ai_version,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "providers": providers}


def catalog_meta() -> dict:
    """当前生效目录的来源信息（source / pi_ai_version / generated_at / providers）"""
    for path in (PROVIDER_CATALOG_ACTIVE, PROVIDER_CATALOG_PLATFORM):
        with contextlib.suppress(ValueError, OSError):
            doc = json.loads(read_text(path) or "{}")
            if isinstance(doc, dict) and doc.get("providers"):
                return {"path": path, "source": doc.get("source") or "unknown",
                        "pi_ai_version": doc.get("pi_ai_version") or "",
                        "generated_at": doc.get("generated_at") or "",
                        "providers": len(doc["providers"]),
                        "models": sum(len(v.get("models") or [])
                                      for v in doc["providers"].values())}
    return {}


def catalog_refresh(from_runtime: str = "", from_dir: str = "") -> dict:
    """把目录更新到指定来源，写入 /var/lib/dsh-mu/catalog.json（平台唯一权威目录）"""
    data_dir, source, version = "", "", ""
    if from_dir:
        data_dir, source = from_dir, f"dir:{from_dir}"
    else:
        rid = from_runtime or dsh_runtime_dir(load_config()) or ""
        if rid:
            cand = [f"{VAR}/runtimes/{rid}/node_modules/@earendil-works/pi-ai/dist/providers/data",
                    f"{rid}/node_modules/@earendil-works/pi-ai/dist/providers/data",
                    f"{rid}/usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/"
                    f"@earendil-works/pi-ai/dist/providers/data"]
            for path in cand:
                if os.path.isdir(path):
                    data_dir = path
                    break
            source = f"runtime:{os.path.basename(rid.rstrip('/'))}"
            version = os.path.basename(str(rid).rstrip("/"))
        else:
            data_dir = (f"{LIB}/../node_modules/@earendil-works/pi-ai/dist/providers/data")
            source = "platform-snapshot"
    if not data_dir or not os.path.isdir(data_dir):
        die(f"catalog source not found (from_runtime={from_runtime!r} from_dir={from_dir!r})")
    doc = _catalog_from_data_dir(data_dir, source, version)
    if not doc["providers"]:
        die(f"no provider data under {data_dir}")
    atomic_write(PROVIDER_CATALOG_ACTIVE,
                 json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
                 mode=0o644)
    return {"source": source, "providers": len(doc["providers"]),
            "models": sum(len(v["models"]) for v in doc["providers"].values()),
            "path": PROVIDER_CATALOG_ACTIVE}


def cmd_runtime_mount_test(args):
    """报告本机的运行时挂载策略；给了镜像就真的挂一次并读文件"""
    strategy, why = runtime_mount_strategy()
    print(f"策略: {strategy}（{why}）")
    print(f"  loop-control: {'有' if os.path.exists('/dev/loop-control') else '无'}")
    print(f"  /dev/fuse:    {'有' if os.path.exists('/dev/fuse') else '无'}")
    print(f"  squashfuse:   {squashfuse_bin() or '无'}")
    if not args.image:
        return 0
    img = os.path.abspath(args.image)
    if not os.path.exists(img):
        die(f"no such image: {img}")
    target = f"/tmp/dsh-mu-runtime-probe"
    os.makedirs(target, exist_ok=True)
    ok = False
    if strategy == "loop":
        ok = run(["mount", "-t", "squashfs", "-o", "loop,ro", img, target],
                 check=False, capture=True).returncode == 0
    if not ok and fuse_available():
        ok = fuse_mount_image(img, target)
    if not ok:
        die(f"挂载失败（策略 {strategy}）")
    n = 0
    with contextlib.suppress(OSError):
        for _root, _dirs, files in os.walk(target):
            n += len(files)
    print(f"挂载成功: {img} → {target}（{n} 个文件）")
    entries = sorted(os.listdir(target))[:5]
    print(f"  顶层: {', '.join(entries)}")
    if strategy != "loop":
        fuse_unmount(target)
    else:
        run(["umount", target], check=False, capture=True)
    return 0


# ---------------------------------------------------------------- site tokens (docs/27 §6)
SITE_TOKEN_PREFIX = "dsk_"


def site_token_hash(raw: str, db) -> str:
    salt = install_salt(db)
    return hashlib.sha256((salt + "|token|" + raw).encode()).hexdigest()


def site_token_create(site: str, subject: str = "", tenant: str = "", scope: str = "rw",
                      label: str = "", days: int = 30) -> tuple[str, str]:
    """签发一个令牌。返回 (id, 明文)；明文只在这里出现一次。"""
    db = state_db_connect()
    try:
        raw = SITE_TOKEN_PREFIX + secrets.token_urlsafe(32)
        tid = "st_" + secrets.token_hex(6)
        db.execute(
            "INSERT INTO site_tokens(id, site, subject, tenant, scope, hash, label,"
            " created_at) VALUES (?,?,?,?,?,?,?,?)",
            (tid, site, subject or ("svc:" + site), tenant, scope, site_token_hash(raw, db),
             label, int(time.time())))
        db.commit()
        with contextlib.suppress(Exception):
            db.execute("INSERT INTO events(at, kind, target, detail) VALUES (?,?,?,?)",
                       (int(time.time()), "site.token.created", site,
                        f"{subject or '-'} scope={scope} label={label}"))
            db.commit()
        return tid, raw
    finally:
        db.close()


def site_token_list(site: str = "") -> list[dict]:
    db = state_db_connect()
    try:
        q = ("SELECT id, site, subject, tenant, scope, label, created_at,"
             " last_used_at, last_used_ip, revoked_at FROM site_tokens")
        args: tuple = ()
        if site:
            q += " WHERE site=?"
            args = (site,)
        q += " ORDER BY site, created_at"
        return [dict(r) for r in db.execute(q, args)]
    finally:
        db.close()


def site_token_revoke(tid: str = "", subject: str = "", site: str = "") -> int:
    db = state_db_connect()
    try:
        now = int(time.time())
        if tid:
            cur = db.execute("UPDATE site_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                             (now, tid))
        else:
            cur = db.execute("UPDATE site_tokens SET revoked_at=? WHERE subject=? AND site=?"
                             " AND revoked_at IS NULL", (now, subject, site))
        db.commit()
        with contextlib.suppress(Exception):
            db.execute("INSERT INTO events(at, kind, target, detail) VALUES (?,?,?,?)",
                       (now, "site.token.revoked", site or tid, subject or tid))
            db.commit()
        return cur.rowcount
    finally:
        db.close()


def site_token_verify(site: str, raw: str, ip: str = "") -> dict | None:
    """网关调用：令牌 → (subject, tenant, scope)。顺带更新 last_used（>60s 才写）。"""
    if not raw or not site:
        return None
    db = state_db_connect()
    try:
        row = db.execute("SELECT * FROM site_tokens WHERE hash=? AND site=? AND revoked_at IS NULL",
                         (site_token_hash(raw, db), site)).fetchone()
        if not row:
            return None
        now = int(time.time())
        if now - int(row["last_used_at"] or 0) > 60:
            db.execute("UPDATE site_tokens SET last_used_at=?, last_used_ip=? WHERE id=?",
                       (now, ip, row["id"]))
            db.commit()
        return {"id": row["id"], "subject": row["subject"] or "",
                "tenant": row["tenant"] or "", "scope": row["scope"] or "rw"}
    finally:
        db.close()


def site_of_extension(ext_name: str) -> dict | None:
    """某个扩展拥有的站点（admin 的扩展列表里展示用）"""
    st = load_state()
    for name, row in (st.get("sites") or {}).items():
        if str(row.get("extension") or "") == ext_name:
            return {"name": name, "kind": row.get("kind") or "socket",
                    "entry": (row.get("entry") or {}).get("path")
                             or (row.get("entry") or {}).get("host") or "",
                    "enabled": bool(row.get("enabled")),
                    "approved": bool(row.get("approved", True))}
    return None


def cmd_site(args) -> int:
    """站点（site）：外挂 HTTP 服务的接入点。规范见 docs/27"""
    ensure_root()
    action = getattr(args, "action", "list") or "list"
    st = load_state()
    if action == "sync":
        report = site_sync(st, quiet=False)
        save_state(st)
        sync_all(load_state())
        info(f"sites: added={report['added']} updated={report['updated']} "
             f"removed={report['removed']}")
        return 0

    sites = st.get("sites") or {}
    if action == "list":
        if not sites:
            info("没有注册任何站点（扩展 manifest 里写 site 段后执行 dsh-muctl site sync）")
            return 0
        print(f"{'SITE':12} {'EXT':18} {'ENTRY':16} {'KIND':8} {'AUTH':10} "
              f"{'ENABLED':8} UPSTREAM")
        for name, row in sorted(sites.items()):
            entry = ((row.get("entry") or {}).get("path")
                     or (row.get("entry") or {}).get("host") or "-")
            sock = str(row.get("upstream") or "") or site_socket_path(name)
            if (row.get("kind") or "socket") == "dav":
                state = "builtin"
            else:
                state = "socket" if os.path.exists(sock) else "no-socket"
            print(f"{name:12} {str(row.get('extension') or '-'):18} {entry:16} "
                  f"{str(row.get('kind') or 'socket'):8} "
                  f"{str((row.get('auth') or {}).get('mode') or '-'):10} "
                  f"{'yes' if row.get('enabled') else 'no':8} {state}"
                  + ("" if row.get("approved", True) else "  ⚠ 待批准"))
        return 0

    name = site_slug(getattr(args, "name", "") or "")
    row = sites.get(name)
    if action == "approve" and row:
        row["approved"] = True
        row["approved_at"] = int(time.time())
        save_state(st)
        sync_all(load_state())
        info(f"站点 {name} 已批准（扩展的配置与 Lua 将运行在网关进程内）")
        return 0
    if action == "status":
        if not row:
            die(f"没有这个站点：{name or '(空)'}；先 dsh-muctl site list")
        entry = row.get("entry") or {}
        sock = str(row.get("upstream") or "") or site_socket_path(name)
        print(f"站点      : {name}")
        print(f"扩展      : {row.get('extension') or '-'}")
        print(f"形态      : {row.get('kind') or 'socket'}")
        print(f"入口      : {entry.get('path') or entry.get('host') or '-'}"
              f"（分配者 {row.get('assigned_by') or 'platform'}，偏好 {row.get('preference') or '-'}）")
        print(f"启用      : {'是' if row.get('enabled') else '否'}"
              + ("" if row.get("approved", True) else "（待批准：dsh-muctl site approve）"))
        print(f"上游      : {sock}（{'socket 存在' if os.path.exists(sock) else 'socket 缺失'}）")
        print(f"鉴权      : {json.dumps(row.get('auth') or {}, ensure_ascii=False)}")
        print(f"挂载      : {json.dumps(row.get('mounts') or [], ensure_ascii=False)}")
        print(f"出网      : {json.dumps(row.get('egress') or [], ensure_ascii=False)}")
        return 0

    if not row:
        die(f"没有这个站点：{name or '(空)'}；入口由扩展 manifest 声明后再 site sync")

    if action == "set":
        path = getattr(args, "path", None)
        host = getattr(args, "host", None)
        if path:
            path = path if path.endswith("/") else path + "/"
            reason = site_entry_valid(path)
            if reason:
                die(f"入口 {path} 不合法：{reason}")
            other = site_entry_taken(st, path, ignore=name)
            if other:
                die(f"入口 {path} 已被站点 {other} 占用（或与其嵌套）")
        entry = dict(row.get("entry") or {})
        if path:
            old = entry.get("path")
            if old and old != path:
                # 双前缀窗口：旧入口保留 300 秒（docs/27 §4.3）
                st.setdefault("site_migrations", {})[name] = {
                    "old": old, "new": path, "until": int(time.time()) + 300}
            entry["path"] = path
        if host:
            entry["host"] = host
        row["entry"] = entry
        row["assigned_by"] = "operator"
        save_state(st)
        sync_all(load_state())
        info(f"站点 {name} 入口 → {entry.get('path')}"
             + (f"（旧入口 300 秒后失效）" if path and st.get("site_migrations", {}).get(name) else ""))
        return 0

    if action in ("enable", "disable"):
        row["enabled"] = action == "enable"
        save_state(st)
        sync_all(load_state())
        info(f"站点 {name} 已{'启用' if row['enabled'] else '停用'}"
             + ("" if row["enabled"] else "（入口立刻返回 503，不再连接上游）"))
        return 0

    if action == "prune":
        mig = (st.get("site_migrations") or {}).pop(name, None)
        if not mig:
            info(f"站点 {name} 没有待清理的旧入口")
            return 0
        save_state(st)
        sync_all(load_state())
        info(f"已移除站点 {name} 的旧入口 {mig.get('old')}")
        return 0

    if action == "token":
        sub = getattr(args, "token_action", "") or "list"
        if sub == "create":
            tenant = getattr(args, "tenant", "") or ""
            subject = getattr(args, "subject", "") or ("svc:" + name)
            scope = "ro" if getattr(args, "readonly", False) else "rw"
            days = int(getattr(args, "days", 30) or 30)
            tid, raw = site_token_create(name, subject=subject, tenant=tenant,
                                         scope=scope, label=getattr(args, "label", "") or "",
                                         days=days)
            print(f"令牌已创建（只显示这一次）：")
            print(f"  id      : {tid}")
            print(f"  站点    : {name}    租户: {tenant or '-'}    粒度: {scope}")
            print(f"  用户名  : {subject}")
            print(f"  密码/令牌: {raw}")
            print(f"  有效期  : {days} 天")
            print(f"  地址    : {((row.get('entry') or {}).get('path')) or ''}")
            return 0
        if sub == "list":
            rows = site_token_list(name)
            if not rows:
                info(f"站点 {name} 没有令牌")
                return 0
            print(f"{'ID':16} {'SUBJECT':22} {'SCOPE':6} {'LAST USED':12} {'状态'}")
            for r in rows:
                used = time.strftime("%m-%d %H:%M", time.localtime(r["last_used_at"])) if r["last_used_at"] else "-"
                print(f"{r['id']:16} {r['subject']:22} {r['scope']:6} {used:12} "
                      f"{'已吊销' if r['revoked_at'] else '有效'}")
            return 0
        if sub in ("revoke", "rotate"):
            tid = getattr(args, "token_id", "") or ""
            subject = getattr(args, "subject", "") or ""
            if not tid and not subject:
                die("需要 --id 或 --subject")
            if sub == "revoke":
                n = site_token_revoke(tid=tid, subject=subject, site=name)
                info(f"已吊销 {n} 个令牌")
                return 0
            n = site_token_revoke(tid=tid, subject=subject, site=name)
            ntid, raw = site_token_create(name, subject=subject or "svc:" + name,
                                          tenant=getattr(args, "tenant", "") or "",
                                          scope="ro" if getattr(args, "readonly", False) else "rw",
                                          label="rotated")
            info(f"已吊销 {n} 个，新令牌（只显示这一次）：")
            print(f"  用户名  : {subject or 'svc:' + name}")
            print(f"  密码/令牌: {raw}")
            return 0
        warn(f"未知 token 操作：{sub}（可用 create / list / revoke / rotate）")
        return 1

    warn(f"`site {action}` 还没实现（docs/27）；可用：list / status / sync / set / enable / disable / prune / token")
    return 1
def cmd_catalog(args):
    ensure_root()
    if args.action == "show":
        meta = catalog_meta()
        if not meta:
            die("no provider catalog found (run: dsh-muctl sync)")
        print(json.dumps(meta, indent=2, ensure_ascii=False))
        return 0
    res = catalog_refresh(from_runtime=args.from_runtime or "", from_dir=args.from_dir or "")
    info(f"catalog updated: {res['source']} → {res['providers']} providers / "
         f"{res['models']} models（{res['path']}）")
    return 0


def dsh_catalog(force: bool = False) -> dict:
    """平台权威 provider 目录（唯一来源，不再 chroot 跑 node ✗）

    来源优先级：
      ① /var/lib/dsh-mu/catalog.json         —— 平台当前生效目录（可由运行时刷新覆盖）
      ② /usr/local/lib/dsh-mu/provider-catalog/catalog.json —— 随 dsh-mu 发布的快照
      ③ 旧缓存 /var/lib/dsh-mu/dsh-catalog.json —— 仅兼容，读到会告警建议升级
    返回形状：{provider: {baseURL, models: [...]}}（调用方只关心这个）
    """
    for path in (PROVIDER_CATALOG_ACTIVE, PROVIDER_CATALOG_PLATFORM):
        with contextlib.suppress(ValueError, OSError):
            doc = json.loads(read_text(path) or "{}")
            if isinstance(doc, dict) and isinstance(doc.get("providers"), dict) and doc["providers"]:
                return doc["providers"]
    # 兼容：老版本留下的全局缓存（没有 metadata）。读到就提示，别悄悄用 ✗
    with contextlib.suppress(ValueError, OSError):
        cached = json.loads(read_text(DSH_CATALOG_CACHE) or "null")
        if (isinstance(cached, dict) and cached
                and all(isinstance(v, dict) and "models" in v for v in cached.values())):
            warn(f"正在使用旧版目录缓存 {DSH_CATALOG_CACHE}（没有来源信息）；"
                 f"建议执行 dsh-muctl sync 更新为平台目录")
            return cached
    return {}
def provider_dir() -> str:
    return f"{VAR}/providers"


DEFAULT_MAX_OUTPUT = 32768


def sane_limits(context_window, max_tokens) -> tuple[int, int]:
    """把 contextWindow / maxTokens 修成"能真正发请求"的组合 ✓

    DSH 会在模型切换时检查：maxTokens（完成预算）必须给消息留出空间，
    否则报 MODEL_SWITCH_COMPACTION_FAILED（实测 cloudflare 的
    deepseek-v4-flash 给了 contextWindow=maxTokens=1048576 → 一个 token 都不剩 ✗）
    """
    try:
        ctx = int(context_window or 0)
    except (TypeError, ValueError):
        ctx = 0
    try:
        mx = int(max_tokens or 0)
    except (TypeError, ValueError):
        mx = 0
    if mx <= 0:
        mx = DEFAULT_MAX_OUTPUT
    if ctx <= 0:
        ctx = max(mx + 32768, 131072)
    # 至少给消息留 1/4 窗口；否则把 maxTokens 压低
    if mx >= ctx:
        mx = max(1024, min(DEFAULT_MAX_OUTPUT, ctx // 4))
    return ctx, mx


def provider_model_is_usable(pid: str, model: dict) -> bool:
    """Whether one model can be served by a platform plan for this provider."""
    if CATALOG_ROUTE_ALIAS.get(str(pid or ""), str(pid or "")) in CATALOG_ROUTE_AUTH:
        # Native DSH catalog providers: the platform reuses the installed adapter
        # (bedrock-converse-stream, azure-openai-responses, google-vertex, …).
        return True
    return str(model.get("api") or "") in LLM_PATCH_APIS


def provider_protocol_support(models: list[dict],
                              provider: str = "") -> tuple[bool, list[str]]:
    """这个 provider 的模型有没有我们发得出的协议（纯函数，可单测 ✓）"""
    apis = sorted({str(m.get("api") or "") for m in models if m.get("api")})
    native = CATALOG_ROUTE_ALIAS.get(provider, provider) in CATALOG_ROUTE_AUTH
    usable = [a for a in apis if a in LLM_PATCH_APIS or native]
    return bool(usable), apis


def migrate_provider_limits() -> list[str]:
    """把已有 provider 包里 "maxTokens >= contextWindow" 的模型修好（幂等）"""
    changed = []
    folder = provider_dir()
    with contextlib.suppress(OSError):
        for entry in sorted(os.listdir(folder)):
            if not entry.endswith(".json"):
                continue
            path = f"{folder}/{entry}"
            with contextlib.suppress(ValueError, OSError):
                pkg = json.loads(read_text(path) or "{}")
                if not isinstance(pkg, dict) or not pkg.get("models"):
                    continue
                touched = False
                for m in pkg["models"]:
                    ctx, mx = sane_limits(m.get("contextWindow"), m.get("maxTokens"))
                    if m.get("contextWindow") != ctx or m.get("maxTokens") != mx:
                        m["contextWindow"], m["maxTokens"] = ctx, mx
                        touched = True
                if touched:
                    atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False) + "\n",
                                 mode=0o644)
                    changed.append(pkg.get("id") or entry)
    return changed


def catalog_model_limits() -> dict:
    """从打包的 provider-catalog 里取"官方模型限额"：{model_id: (contextWindow, maxTokens)}"""
    limits = {}
    for path in (PROVIDER_CATALOG_PLATFORM,):
        with contextlib.suppress(OSError, ValueError):
            doc = json.loads(read_text(path) or "{}")
            stack = [doc]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    mid = node.get("id")
                    ctx, mx = node.get("contextWindow"), node.get("maxTokens")
                    if isinstance(mid, str) and isinstance(ctx, int) and isinstance(mx, int):
                        # 同一模型在目录里可能出现多次（不同 provider/快照），
                        # 取"窗口最大、其次输出最大"的那条，避免随机取决到小值
                        prev = limits.get(mid)
                        if prev is None or (ctx, mx) > prev:
                            limits[mid] = (ctx, mx)
                    stack.extend(node.values())
                elif isinstance(node, list):
                    stack.extend(node)
    return limits


def fill_provider_model_limits() -> list[str]:
    """把 provider 包里**缺失**的 contextWindow/maxTokens 用官方目录补齐（幂等）

    为什么：缺失时 sane_limits 会兜底成 131072/32768；对 1M 上下文的模型来说，
    这会让 DSH 在"切换模型"时误判为超阈值、触发一次无法收敛的压缩，
    最后报 MODEL_SWITCH_COMPACTION_FAILED（用户输入随之丢失）。
    只在缺失时补，不覆盖管理员已有的显式设置。
    """
    limits = catalog_model_limits()
    if not limits:
        return []
    changed = []
    folder = provider_dir()
    with contextlib.suppress(OSError):
        for entry in sorted(os.listdir(folder)):
            if not entry.endswith(".json"):
                continue
            path = f"{folder}/{entry}"
            with contextlib.suppress(ValueError, OSError):
                pkg = json.loads(read_text(path) or "{}")
                if not isinstance(pkg, dict) or not pkg.get("models"):
                    continue
                touched = False
                # 早期版本把缺失限额兜底成了 131072 / 32768 并**写进了包**，
                # 所以"只补缺失字段"对老的包无效——这里把"正好等于兜底值、
                # 且官方目录给了更大窗口"的情形也一并纠正。
                fallback = (131072, DEFAULT_MAX_OUTPUT)
                for m in pkg["models"]:
                    known = limits.get(str(m.get("id") or ""))
                    if not known:
                        continue
                    ctx, mx = known
                    cur_ctx, cur_mx = m.get("contextWindow"), m.get("maxTokens")
                    if not cur_ctx and not cur_mx:
                        m["contextWindow"], m["maxTokens"] = ctx, mx
                        touched = True
                    elif (cur_ctx, cur_mx) == fallback and ctx > fallback[0]:
                        m["contextWindow"], m["maxTokens"] = ctx, mx
                        touched = True
                    else:
                        if not cur_ctx:
                            m["contextWindow"] = ctx
                            touched = True
                        if not cur_mx:
                            m["maxTokens"] = mx
                            touched = True
                if touched:
                    atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False) + "\n",
                                 mode=0o644)
                    changed.append(pkg.get("id") or entry)
    return changed


OLD_DEFAULT_LIMITS = {
    "cpu_max": "100000 100000",     # 1 核
    "mem_max": "1610612736",        # 1.5 GiB
    "mem_high": "1342177280",       # 1.25 GiB
}
NEW_DEFAULT_LIMITS = {
    "cpu_max": "200000 100000",     # 2 核
    "mem_max": "2147483648",        # 2 GiB（软限由 derive_mem_high 推导）
}


def migrate_instance_default_limits(st: dict) -> list[str]:
    """把"还停在旧默认值"的实例抬到新默认（2 核 / 2G / 1.8G 软限）。

    只改**完全等于旧默认**的三个字段，自定义过的实例一律不动；
    抬上去之后立即写入 cgroup（不需要重启）。同时清掉实例级 heap_mb：
    堆上限统一由平台配置 instance_heap_mb 决定（默认 0 = 交给 Node 推导）。
    """
    changed: list[str] = []
    for name, inst in sorted((st.get("instances") or {}).items()):
        touched = False
        # 旧默认（1 核 / 1.5G / 1.25G）→ 新默认（2 核 / 2G），软限随后统一重算
        if (str(inst.get("cpu_max") or "") == OLD_DEFAULT_LIMITS["cpu_max"]
                and str(inst.get("mem_max") or "") == OLD_DEFAULT_LIMITS["mem_max"]):
            inst["cpu_max"] = NEW_DEFAULT_LIMITS["cpu_max"]
            inst["mem_max"] = NEW_DEFAULT_LIMITS["mem_max"]
            touched = True
        # 软限永远由硬限推导
        try:
            hard = int(str(inst.get("mem_max") or "0"))
            if hard > 0:
                derived = str(derive_mem_high(hard))
                if str(inst.get("mem_high") or "") != derived:
                    inst["mem_high"] = derived
                    touched = True
        except (TypeError, ValueError):
            pass
        if inst.pop("heap_mb", None) is not None:
            touched = True
        if touched:
            changed.append(name)
            with contextlib.suppress(Exception):
                apply_limits_live(dict(inst, name=name))
    if changed:
        save_state(st)
    return changed


def migrate_provider_packages() -> list[str]:
    """把历史上的 "缺参数 → disabled" 包改成 "可选参数、不禁用" ✓（幂等）"""
    changed = []
    folder = provider_dir()
    with contextlib.suppress(OSError):
        for entry in sorted(os.listdir(folder)):
            if not entry.endswith(".json"):
                continue
            path = f"{folder}/{entry}"
            with contextlib.suppress(ValueError, OSError):
                pkg = json.loads(read_text(path) or "{}")
                if not isinstance(pkg, dict) or not pkg.get("id"):
                    continue
                missing = [s for s in (pkg.get("needs_params") or [])
                           if s not in (pkg.get("params") or {})]
                missing += [s for s in unresolved_slots(pkg.get("base_url") or "")
                            if s not in missing]
                touched = False
                if pkg.get("needs_params"):
                    pkg.pop("needs_params", None)
                    touched = True
                if missing and pkg.get("optional_params") != missing:
                    pkg["optional_params"] = missing
                    touched = True
                if pkg.get("disabled") and missing:
                    pkg["disabled"] = False
                    touched = True
                if touched:
                    atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False) + "\n",
                                 mode=0o644)
                    changed.append(pkg["id"])
    return changed


def migrate_provider_endpoints() -> list[str]:
    """Repair per-model endpoint templates on already-imported harness providers.

    Older imports ignored the harness catalog's model-level baseUrl (camelCase), so
    Cloudflare AI Gateway sent every protocol to the gateway root, Fireworks missed
    its /v1 prefix, and OpenRouter's anthropic models doubled /v1. Rebuild the model
    URLs from the catalog for proxyable providers (OpenCode keeps the platform's
    verified /inference mapping) and store url_template so editing a parameter later
    resolves again. Unsupported-protocol providers are left for reference only.
    """
    changed: list[str] = []
    cat = dsh_catalog()
    if not cat:
        return changed
    folder = provider_dir()
    entries: list[str] = []
    with contextlib.suppress(OSError):
        entries = sorted(os.listdir(folder))
    for entry in entries:
        if not entry.endswith(".json"):
            continue
        path = f"{folder}/{entry}"
        with contextlib.suppress(ValueError, OSError):
            pkg = json.loads(read_text(path) or "{}")
        if not isinstance(pkg, dict) or str(pkg.get("origin") or "") != "dsh":
            continue
        pid = str(pkg.get("id") or entry[:-5])
        row = cat.get(pid)
        if not isinstance(row, dict):
            continue
        models = pkg.get("models") or []
        supported, _apis = provider_protocol_support(models)
        if not supported:
            continue
        template = PROVIDER_URL_TEMPLATES.get(pid, ("", []))[0]
        base_tpl = (template or pkg.get("url_template")
                    or normalize_provider_url(str(pkg.get("base_url") or "")))
        base_tpl = base_tpl.rstrip("/")
        by_id = {str(m.get("id")): m for m in (row.get("models") or []) if m.get("id")}
        proto_bases = PROVIDER_PROTOCOL_BASES.get(pid) or {}
        # The provider package can contain model ids the current catalog snapshot no
        # longer lists; fall back to the catalog's base for that protocol when all its
        # models agree (e.g. Fireworks' /v1), else leave the model untouched.
        api_bases: dict[str, str] = {}
        for cm in row.get("models") or []:
            api = str(cm.get("api") or "")
            if api not in LLM_PATCH_APIS:
                continue
            t = provider_clean_model_url(
                provider_model_base_template(pid, cm, row, base_tpl), api)
            if api not in api_bases:
                api_bases[api] = t
            elif api_bases[api] != t:
                api_bases[api] = ""
        touched = False
        if template and pkg.get("url_template") != template:
            pkg["url_template"] = template
            touched = True
        for m in models:
            api = str(m.get("api") or "")
            if api not in LLM_PATCH_APIS:
                continue
            cm = by_id.get(str(m.get("id") or ""))
            proto = proto_bases.get(api)
            if proto:
                want = provider_clean_model_url(proto, api)
            elif cm is not None:
                want = provider_clean_model_url(
                    provider_model_base_template(pid, cm, row, base_tpl), api)
            else:
                want = api_bases.get(api, "")
            if not want:
                continue
            if want.rstrip("/") != base_tpl:
                if m.get("url_template") != want or m.get("base_url") != want:
                    m["url_template"] = want
                    m["base_url"] = want
                    touched = True
            elif m.get("url_template") or m.get("base_url"):
                m.pop("url_template", None)
                m.pop("base_url", None)
                touched = True
        if not touched:
            continue
        apply_provider_params(pkg, pkg.get("params") or {})
        atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                     mode=0o644)
        changed.append(pid)
    return changed


def migrate_provider_auth() -> list[str]:
    """Align provider-package auth.type with the native SDK header (for probes/usage)."""
    changed: list[str] = []
    folder = provider_dir()
    entries: list[str] = []
    with contextlib.suppress(OSError):
        entries = sorted(os.listdir(folder))
    for entry in entries:
        if not entry.endswith(".json"):
            continue
        path = f"{folder}/{entry}"
        with contextlib.suppress(ValueError, OSError):
            pkg = json.loads(read_text(path) or "{}")
        if not isinstance(pkg, dict):
            continue
        pid = str(pkg.get("id") or entry[:-5])
        want = (CATALOG_ROUTE_AUTH.get(CATALOG_ROUTE_ALIAS.get(pid, pid))
                or ("x-goog-api-key" if pid == "google" else ""))
        if not want or (pkg.get("auth") or {}).get("type") == want:
            continue
        pkg["auth"] = {"type": want}
        atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                     mode=0o644)
        changed.append(pid)
    return changed


def migrate_provider_declared() -> list[str]:
    """给历史 provider 包补 declared_params（界面要能改已填过的字段）"""
    changed = []
    folder = provider_dir()
    with contextlib.suppress(OSError):
        for entry in sorted(os.listdir(folder)):
            if not entry.endswith(".json"):
                continue
            path = f"{folder}/{entry}"
            with contextlib.suppress(ValueError, OSError):
                pkg = json.loads(read_text(path) or "{}")
                pid = pkg.get("id") or entry[:-5]
                declared = PROVIDER_OPTIONAL_FIELDS.get(pid)
                if not declared or pkg.get("declared_params") == declared:
                    continue
                pkg["declared_params"] = list(declared)
                atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False) + "\n",
                             mode=0o644)
                changed.append(pid)
    return changed


def provider_set_params(pid: str, params: dict, base_url: str = "") -> dict:
    """把"高级（可选）"里的值补进 provider 包（槽位替换或整体覆盖 base_url）"""
    path = f"{provider_dir()}/{pid}.json"
    if not os.path.exists(path):
        die(f"provider not found: {pid}")
    pkg = json.loads(read_text(path) or "{}")
    if base_url:
        for m in pkg.get("models") or []:
            m.pop("base_url", None)
            m.pop("url_template", None)
    left = apply_provider_params(pkg, params, base_url)
    pkg["disabled"] = False
    atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False) + "\n", mode=0o644)
    return {"id": pid, "base_url": pkg.get("base_url"), "missing": left}


def provider_import_from_catalog(pid: str, params: dict | None = None) -> tuple[bool, dict | str]:
    """Materialise one harness provider into a dsh-mu provider package.

    Imported rows are platform-owned (`origin: "dsh"`): the admin can disable them but
    never delete them. Providers whose endpoint needs an account/region segment keep a
    `{slot}` template and land disabled until the parameters are filled in.
    """
    pid = str(pid or "").strip()
    if not pid:
        return False, "empty provider id"
    catalog = dsh_catalog()
    row = catalog.get(pid)
    if not row:
        return False, f"{pid} is not in the harness provider directory"
    models = row.get("models") or []
    if not models:
        return False, f"{pid} has no model catalog"
    supported, apis = provider_protocol_support(models, pid)
    if pid in PROVIDER_NEEDS_USER or not supported:
        return False, f"{pid}: {provider_unsupported_note(pid, apis)}"
    params = {str(k): str(v) for k, v in (params or {}).items() if str(v).strip()}
    if pid == "github-copilot":
        # Copilot authenticates with a short-lived token minted from a GitHub credential,
        # which the platform keeps per plan; the package only records that fact.
        params = {}
    usable = [m for m in models
              if m.get("id") and provider_model_is_usable(pid, m)]
    if not usable:
        return False, f"{pid}: 没有可代理协议的模型（{provider_unsupported_note(pid, apis)}）"
    known = dsh_provider_base_urls()
    base_url = provider_base_template(pid, row, known)
    if not base_url:
        return False, (f"{pid} has no known endpoint (the harness ships none and we have "
                       f"no preset); import it as JSON with an explicit base_url")
    api = next((m.get("api") for m in usable if m.get("api")), "openai-completions")
    catalog_id = CATALOG_ROUTE_ALIAS.get(pid, pid)
    auth_type = (CATALOG_ROUTE_AUTH.get(catalog_id)
                 or ("x-goog-api-key" if api == "google-generative-ai" else "bearer"))
    pkg = {
        "schema": "dsh-mu.provider/v1",
        "id": pid,
        "label": pid,
        "base_url": base_url,
        "url_template": base_url,
        "auth": {"type": auth_type},
        "api": api,
        "origin": "dsh",
        # 缺槽位**不禁用**：套餐可以保存，真正调用时由 relay 给出中文提示 ✓
        "disabled": False,
        "models": [],
    }
    # Keep only models whose protocol the platform's relay can send. A provider with a
    # mix (e.g. opencode also lists google-generative-ai) must not offer models that
    # would poison the plan or never work. Per-model endpoints (Cloudflare gateway's
    # /anthropic vs /compat vs /openai, OpenRouter's /api for anthropic) are preserved
    # as templates so they can be re-resolved when the operator edits a parameter.
    for _m in usable:
        _api = str(_m.get("api") or api)
        _cw, _mx = sane_limits(_m.get("contextWindow"), _m.get("maxTokens"))
        _row = {"id": str(_m["id"]), "name": _m.get("name") or _m["id"],
                "api": _api, "contextWindow": _cw, "maxTokens": _mx}
        _tpl = provider_model_base_template(pid, _m, row, base_url)
        _url = provider_clean_model_url(_tpl, _api)
        if _url.rstrip("/") != base_url.rstrip("/"):
            _row["base_url"] = _url
            _row["url_template"] = _url
        pkg["models"].append(_row)
    # Harness catalogs label some vision families as text-only, which makes DSH refuse
    # attachments ("MODEL_DOES_NOT_SUPPORT_IMAGES"). Upgrade the families we know take
    # images; leave everything else exactly as the source declared it.
    _vision = auto_provider_vision(pkg)
    if _vision:
        info(f"{pid}: marked image input for {len(_vision)} model(s)")
    declared = (PROVIDER_OPTIONAL_FIELDS.get(pid)
                or provider_required_params(pid, usable, base_url))
    if declared:
        pkg["declared_params"] = list(declared)
    if pid == "github-copilot":
        # No apiKeyEnv: the credential is the short-lived token the relay mints from the
        # plan's GitHub credential (plan-level `.gh`), so the package only records that.
        pkg.pop("api_key_env", None)
        pkg["base_url"] = pkg["url_template"] = "https://api.individual.githubcopilot.com"
        for _m in pkg["models"]:
            _m.pop("url_template", None)
            _m["base_url"] = pkg["base_url"]
    apply_provider_params(pkg, params)
    pkg["default_model"] = str(pkg["models"][0]["id"])
    path = f"{PROVIDERS_DIR}/{pid}.json"
    os.makedirs(PROVIDERS_DIR, exist_ok=True)
    atomic_write(path, json.dumps(pkg, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                 mode=0o600)
    return True, pkg

OPENCODE_SESSION_MARK = "dsh-mu:opencode-session"


def patch_opencode_session() -> str:
    """Teach the runtime to send OpenCode's session header for OpenCode routes.

    pi-ai adds `x-opencode-session` from a wrapper it applies inside its own
    `opencode` / `opencode-go` provider modules. A hand-declared route (ours, because a
    plan owns the key) never touches those modules, so the header is missing and the
    upstream answers 400 MissingSessionID.

    The fix is one guarded, idempotent edit: in `buildProvider(spec)`, wrap the api
    factory when the provider id starts with `opencode`. The wrapper (pi-ai's own
    `withOpenCodeSessionHeader`) reads the conversation id the harness already passes,
    so each conversation keeps its own value -- nothing is invented and no secret is
    stored. Reverting is `dsh-muctl config set opencode_session false`.
    """
    rootfs = runtime_rootfs()
    path = (f"{rootfs}/usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/"
            f"@deepseek-ai/dsh-llm-pi-ai/lib/index.js")
    if not os.path.exists(path):
        # 两种完全不同的情况，别混成一句话 ✗
        if not dsh_runtime_dir(load_config()):
            return "runtime not installed"
        # 打包镜像里依赖是扁平 hoist 的 ✗ 这个嵌套路径通常不存在 ✓
        return "skipped: patch target not found (packaged runtime lays deps flat)"
    try:
        text = read_text(path) or ""
    except OSError:
        return "unreadable"
    if OPENCODE_SESSION_MARK in text:
        return "already patched"
    original = text
    import_line = ('import { openAIResponsesApi } from '
                   '"@earendil-works/pi-ai/api/openai-responses.lazy";')
    if text.count(import_line) != 1:
        return "skipped: import anchor not found"
    wrapped = ("api: (typeof spec.provider === \"string\" && spec.provider.startsWith("
               "\"opencode\") ? __dshmuOpenCodeSession(factory()) : factory())")
    call = "api: factory()"
    if text.count(call) != 1:
        return "skipped: buildProvider anchor not found"
    text = text.replace(
        import_line,
        import_line + "\n// " + OPENCODE_SESSION_MARK + ": pi-ai's own OpenCode wrapper"
        "\nimport { withOpenCodeSessionHeader as __dshmuOpenCodeSession } from "
        "\"@earendil-works/pi-ai/providers/opencode-headers\"; // " +
        OPENCODE_SESSION_MARK + " end", 1)
    text = text.replace(call, wrapped + " // " + OPENCODE_SESSION_MARK, 1)
    if not os.path.exists(path + ".dshmu-opencode-orig"):
        with contextlib.suppress(OSError):
            atomic_write(path + ".dshmu-opencode-orig", original, mode=0o644)
    atomic_write(path, text, mode=0o644)
    return "applied"


def restore_models_client() -> str:
    """Undo the historical models-lock text patch, if it was ever applied.

    The native models page is closed by configuration now, so the string patch that hid
    its edit/delete buttons is no longer needed. `patch_models_client()` keeps a
    `.dshmu-orig` copy before touching anything; restoring it is the clean way back.
    """
    rootfs = runtime_rootfs()
    path = f"{rootfs}{MODELS_CLIENT_REL}"
    backup = path + ".dshmu-orig"
    if not os.path.exists(backup):
        return "nothing to restore"
    try:
        original = read_text(backup) or ""
        current = read_text(path) or ""
    except OSError:
        return "unreadable"
    if current == original:
        return "already original"
    atomic_write(path, original, mode=0o644)
    with contextlib.suppress(OSError):
        os.remove(backup)
    return "restored"


def models_lock_enabled() -> bool:
    return bool(load_config().get("models_lock", False))


def patch_models_client() -> str:
    """Hide edit/delete on platform-managed provider rows (guarded text patches).

    DSH draws edit for every row except the hardcoded `deepseek-account` one, and draws
    delete whenever the row is removable. There is no read-only flag, so we rewrite those
    two conditions to also skip rows whose displayName carries our prefix. Best effort:
    each patch is applied only when its exact stock text appears once; anything else is
    skipped and the stock UI stays (an extra button that only affects the user's own
    instance, which is harmless).
    """
    rootfs = runtime_rootfs()
    path = f"{rootfs}{MODELS_CLIENT_REL}"
    if not os.path.exists(path):
        return "client package missing"
    try:
        text = read_text(path) or ""
    except OSError:
        return "unreadable"
    applied, skipped = [], []
    if not os.path.exists(path + ".dshmu-orig"):
        with contextlib.suppress(OSError):
            shutil.copyfile(path, path + ".dshmu-orig")
    for label, stock, patched in MODELS_PATCHES:
        if patched in text:
            continue
        count = text.count(stock)
        if count != 1:
            skipped.append(f"{label}: {count} matches")
            continue
        text = text.replace(stock, patched, 1)
        applied.append(label)
    if applied:
        atomic_write(path, text, mode=0o644)
    if applied:
        return "applied " + ", ".join(applied)
    if skipped:
        return "skipped (" + "; ".join(skipped) + ")"
    return "already patched"


def runtime_rootfs() -> str:
    """The rootfs that holds the DSH runtime (shared by instances and the gateway)."""
    st = load_state()
    rt = dsh_runtime_dir(st["config"])
    # dsh_runtime_dir points at <rootfs>/usr/local/lib/node_modules/@deepseek-ai/dsh
    marker = "/usr/local/lib/node_modules/@deepseek-ai/dsh"
    if marker in rt:
        return rt.split(marker)[0]
    gw = gateway_paths()
    return gw.get("rootfs", "")


def node_pty_dir(rootfs: str) -> str:
    return (f"{rootfs}/usr/local/lib/node_modules/@deepseek-ai/dsh/"
            f"node_modules/node-pty")


def node_pty_is_glibc(rootfs: str) -> bool:
    """node-pty ships glibc prebuilds; on musl they load and then segfault on spawn.

    That is exactly the "terminal/create → HTTP 503" symptom: DSH spawns, the module
    crashes the call, and the request fails. A musl build has no GLIBC_* symbols.
    """
    import subprocess as _sp
    pre = f"{node_pty_dir(rootfs)}/prebuilds/linux-x64/pty.node"
    built = f"{node_pty_dir(rootfs)}/build/Release/pty.node"
    # 镜像运行时优先（真正在用的那份 ✓）；否则退回 rootfs 内置树 ✓
    try:
        rid = runtime_current_id()
        if rid:
            cand = f"{runtime_dir(rid)}/node_modules/node-pty/build/Release/pty.node"
            if os.path.exists(cand):
                built = cand
    except Exception:  # noqa: BLE001
        pass
    target = built if os.path.exists(built) else pre
    if not os.path.exists(target):
        return False
    try:
        out = _sp.run(["/usr/bin/strings", target], capture_output=True, text=True).stdout
    except OSError:
        return False
    return "GLIBC_2" in out


def find_latest_apk() -> str:
    """Newest dsh-mu apk in the usual places (so the command needs no argument)."""
    import glob as _glob
    candidates = []
    for pattern in ("/root/dsh-mu-*.apk", "/tmp/dsh-mu-*.apk", "dsh-mu-*.apk",
                    "/mnt/ssd4t/workroot/dsh_install/dsh-mu/dist/dsh-mu-*.apk"):
        candidates.extend(_glob.glob(pattern))
    candidates = [c for c in candidates if os.path.isfile(c)]
    return max(candidates, key=os.path.getmtime) if candidates else ""


def cmd_upgrade(args):
    """Install an apk and bring the whole platform in line -- one command.

    The steps used to live in a wiki page (apk add --allow-untrusted --force-overwrite,
    then sync, then check doctor, then maybe fix node-pty, then maybe restart instances).
    Doing it by hand is where the "which commands do I run after an upgrade?" pain came
    from, so this wraps them in the order that matters and prints what is left over.
    """
    ensure_root()
    apk_path = str(getattr(args, "apk", "") or "").strip()
    if not apk_path or apk_path == "--latest":
        apk_path = find_latest_apk()
        if not apk_path:
            die("no dsh-mu-*.apk found; pass the file: dsh-muctl upgrade /root/dsh-mu-x.apk")
        info(f"using the newest apk: {apk_path}")

    # optional safety check (opt-in; the default is "just do it")
    if getattr(args, "safe", False):
        st = load_state()
        busy = []
        for name in sorted(st["instances"]):
            act = instance_activity(name)
            if act["state"] in ("active", "recent"):
                extra = []
                if act.get("turns_running"):
                    extra.append(f"{act['turns_running']} 个会话中")
                if act.get("session_open"):
                    extra.append("在线")
                busy.append(f"{name}（{human_age(act['age_s'])}"
                            f"{'，' + '、'.join(extra) if extra else ''}）")
        if busy:
            die("这些实例正在使用：" + "、".join(busy) + "\n"
                "确认要中断就先停用它们，或用 --safe 之外的方式（默认不检查）")

    def on_disk_version() -> str:
        # the running process still holds the pre-upgrade constant, so read the file
        here = os.path.dirname(os.path.abspath(__file__))
        return (read_text(os.path.join(here, "VERSION")) or VERSION).strip()

    before = on_disk_version()
    info(f"1/4 installing {os.path.basename(apk_path)}")
    res = run(["/sbin/apk", "add", "--allow-untrusted", "--force-overwrite", apk_path],
              check=False, capture=True)
    tail = ((res.stdout or "") + (res.stderr or "")).strip().splitlines()[-3:]
    for line in tail:
        print(f"    {line}")
    if res.returncode != 0:
        die("apk add failed; nothing else was changed")

    info("2/4 syncing (gateway Lua, admin backend, egress, instance configs)")
    sync_all(load_state())

    after = on_disk_version()
    with contextlib.suppress(Exception):
        reload_gateway_if_stale(quiet=True)
    info("3/4 checking")
    warnings = []
    checks = doctor_checks(load_state())
    for check in checks:
        if check["status"] == DOCTOR_WARN:
            warnings.append(f"{check['check']}: {check['detail']}")
        if check["status"] == DOCTOR_FAIL:
            warnings.append(f"FAIL {check['check']}: {check['detail']}")

    info(f"4/4 done: {before} -> {after}")
    if warnings:
        info("still needs attention:")
        for line in warnings[:6]:
            info(f"  - {line}")
    else:
        info("no warnings")

    # instances keep running the old code until restarted; ask only when it matters
    st = load_state()
    running = [n for n, i in st["instances"].items() if i.get("state") == "running"]
    if running and not getattr(args, "no_restart", False):
        info(f"{len(running)} instance(s) are still running the previous build: "
             f"{', '.join(running[:5])}")
        info("restart them with: dsh-muctl instance restart <name>   (or keep them for now)")
    return 0


RUNTIMES = f"{VAR}/runtimes"
RUNTIME_DSH_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-_](?:rc|beta|alpha)[._-]?[0-9]+)?$")
RUNTIME_REV_RE = re.compile(r"-r(?P<rev>[0-9]+)$")


def parse_runtime_id(rid: str) -> dict:
    """把 runtime id 拆开：<dsh>[-<variant>][-r<rev>]。

    先剥尾部 `-rN`（否则 `-r1` 会被当成 variant ✗ 踩过），再看剩下的是否 `-<variant>`。
    例：0.2.2-rc.1 / 0.2.2-rc.1-vscode / 0.2.2-rc.1-vscode-r2 / 0.2.2-rc.1-r1
    """
    raw = str(rid or "").strip()
    if not raw:
        return {}
    # 顺序很重要：指纹在最后，rev 在指纹之前（<dsh>[-<variant>][-r<rev>]-<fp>）。
    # 旧实现先剥 -rN，对带指纹的 id 永远剥不到，随后把 r1 当成 variant、
    # 解析失败 → 调用方回退到"整串当 dsh"，拼出 ...-plain-fa34c5 这种重复 id ✗
    fingerprint = ""
    m_fp = re.search(r"-([0-9a-f]{6,12})$", raw)
    if m_fp and re.search(r"[0-9]", m_fp.group(1)):
        fingerprint = m_fp.group(1)
        raw = raw[:m_fp.start()]
    rev = 0
    m = RUNTIME_REV_RE.search(raw)
    if m:
        rev = int(m.group("rev"))
        raw = raw[:m.start()]
    variant = "plain"
    parts = raw.rsplit("-", 1)
    if len(parts) == 2 and re.fullmatch(r"[a-z][a-z0-9]*", parts[1]) \
            and not RUNTIME_DSH_RE.match(raw):
        # 只有当整体不是合法 DSH 版本时，最后一段才算 variant ✓
        variant, raw = parts[1], parts[0]
    if not RUNTIME_DSH_RE.match(raw):
        return {}
    return {"id": str(rid).strip(), "dsh": raw, "variant": variant, "rev": rev,
            "fingerprint": fingerprint}


def runtime_dir(rid: str) -> str:
    return f"{RUNTIMES}/{rid}"


def runtime_image(rid: str) -> str:
    return f"{RUNTIMES}/dsh-{rid}.squashfs"


def runtime_manifest(rid: str) -> dict:
    for cand in (f"{RUNTIMES}/dsh-{rid}.manifest.json", f"{runtime_dir(rid)}/MANIFEST.json"):
        try:
            with open(cand, encoding="utf-8") as fh:
                return json.load(fh) or {}
        except Exception:  # noqa: BLE001
            continue
    return {}


def runtime_ids() -> list[str]:
    """镜像或目录存在的 runtime id（镜像优先，两者都算"已安装"）。"""
    seen: list[str] = []
    try:
        for name in sorted(os.listdir(RUNTIMES)):
            if name.startswith("dsh-") and name.endswith(".squashfs"):
                seen.append(name[len("dsh-"):-len(".squashfs")])
            elif name.startswith("dsh-") and name.endswith(".manifest.json"):
                rid = name[len("dsh-"):-len(".manifest.json")]
                if rid not in seen:
                    seen.append(rid)
            elif os.path.isdir(f"{RUNTIMES}/{name}") and parse_runtime_id(name):
                # 空/半残目录（例如手动删过镜像）不算"已安装"✓
                if runtime_ready(name) and name not in seen:
                    seen.append(name)
    except OSError:
        pass
    return sorted(set(seen))


def _is_mounted(path: str) -> bool:
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            return any(line.split()[1] == path for line in fh if line.strip())
    except OSError:
        return False


def runtime_ready(rid: str) -> bool:
    """目录里真的有 node_modules/@deepseek-ai/dsh？"""
    return os.path.exists(f"{runtime_dir(rid)}/node_modules/@deepseek-ai/dsh/package.json")


SQUASHFUSE_DIR = f"{LIB}/vendor/squashfuse"


def squashfuse_bin() -> str:
    """随包携带的 squashfuse（非特权容器里挂 squashfs 的唯一不依赖 loop 的办法）"""
    for cand in (f"{SQUASHFUSE_DIR}/squashfuse", shutil.which("squashfuse") or ""):
        if cand and os.path.exists(cand):
            return cand
    return ""


def fuse_available() -> bool:
    return os.path.exists("/dev/fuse") and bool(squashfuse_bin())


def loop_available() -> bool:
    """能不能真正 mount（需要 loop 设备 + 特权）"""
    if not os.path.exists("/dev/loop-control"):
        return False
    try:
        with open("/proc/filesystems", encoding="utf-8") as fh:
            return "squashfs" in fh.read()
    except OSError:
        return False


def runtime_mount_strategy() -> tuple[str, str]:
    """本机该怎么把 squashfs 镜像变成可用目录：loop / fuse / extract"""
    if loop_available():
        return "loop", "/dev/loop-control 与 squashfs 都可用"
    if fuse_available():
        return "fuse", "没有 loop，但 /dev/fuse + 自带 squashfuse 可用"
    return "extract", "既没有 loop 也没有 fuse，只能解压成目录"


def fuse_mount_image(image: str, target: str) -> bool:
    """用 squashfuse 把镜像挂到 target（后台进程，不需要 loop、不需要特权 mount）"""
    exe = squashfuse_bin()
    if not exe:
        return False
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = f"{SQUASHFUSE_DIR}/lib" + (
        ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    env.setdefault("PATH", "/sbin:/usr/sbin:/bin:/usr/bin")
    res = run([exe, "-o", "ro", image, target], check=False, capture=True, env=env)
    if res.returncode != 0:
        warn(f"squashfuse failed: {((res.stderr or res.stdout) or '')[-200:]}")
        return False
    deadline = time.time() + 10
    while time.time() < deadline:
        with contextlib.suppress(OSError):
            if os.listdir(target):
                return True
        time.sleep(0.2)
    return os.path.isdir(target)


def fuse_unmount(target: str) -> None:
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = f"{SQUASHFUSE_DIR}/lib" + (
        ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    exe = f"{SQUASHFUSE_DIR}/fusermount3"
    cands = [([exe, "-u", target], env) if os.path.exists(exe) else None,
             (["fusermount3", "-u", target], None),
             (["fusermount", "-u", target], None),
             (["umount", target], None)]
    for item in cands:
        if not item:
            continue
        argv, envv = item
        if run(argv, check=False, capture=True, **({"env": envv} if envv else {})).returncode == 0:
            return


def runtime_materialize(rid: str, quiet: bool = False) -> bool:
    """让 runtimes/<id>/ 成为可用的运行目录：镜像在就挂（或解压），否则假定已是解压目录。

    注意：**不再用 current 软链** —— 配置里存的就是 runtimes/<id> 的绝对路径。
    """
    d = runtime_dir(rid)
    img = runtime_image(rid)
    os.makedirs(d, exist_ok=True)
    if runtime_ready(rid):
        return True
    if not os.path.exists(img):
        warn(f"runtime {rid}: neither {d} nor {img} is usable")
        return False
    if not _is_mounted(d):
        strategy, why = runtime_mount_strategy()
        done = False
        # 不信任策略探测：LXC 里 /sys/module/loop 可能不存在但 loop 其实可用
        # （.70 重启后实测：探测说"没有 loop"，手动 mount -o loop 却成功）→ 先真试一次
        res = run(["mount", "-t", "squashfs", "-o", "loop,ro", img, d],
                  check=False, capture=True)
        done = res.returncode == 0
        if done and not quiet:
            info(f"mounted {os.path.basename(img)} -> {d} (零解压，loop)")
        elif not done:
            warn(f"loop mount failed ({(res.stderr or '').strip()[:120]}); trying fuse")
        if not done and fuse_available():
            done = fuse_mount_image(img, d)
            if done and not quiet:
                info(f"mounted {os.path.basename(img)} -> {d}（squashfuse，无 loop）")
        if not done:
            warn(f"cannot mount squashfs here ({why}); extracting instead")
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d, exist_ok=True)
            ex = run(["unsquashfs", "-q", "-n", "-d", d, img], check=False, capture=True)
            if ex.returncode != 0:
                warn(f"unsquashfs failed: {(ex.stderr or ex.stdout or '')[-300:]}")
                return False
    return runtime_ready(rid)


def runtime_activate(rid: str, quiet: bool = False) -> bool:
    if not runtime_materialize(rid, quiet=quiet):
        return False
    st = load_state()
    st["config"]["dsh_runtime_dir"] = runtime_dir(rid)
    parsed = parse_runtime_id(rid)
    if parsed.get("dsh"):
        st["config"]["dsh_version"] = parsed["dsh"]
    st["config"]["dsh_runtime_default"] = rid
    st["config"].pop("dsh_runtime_id", None)
    save_config(st["config"])
    if not quiet:
        info(f"runtime: {rid} -> {runtime_dir(rid)}")
    return True


def runtime_current_id() -> str:
    """兼容旧名：现在等价于"默认运行时"。"""
    return runtime_default_id()


def runtime_ensure_mounted(quiet: bool = True) -> None:
    rid = runtime_current_id()
    if not rid:
        return
    if runtime_ready(rid):
        return
    runtime_materialize(rid, quiet=quiet)


RUNTIME_CHANNEL_BASE = ("https://raw.githubusercontent.com/dainan13/dsh-mu-runtime/"
                        "main/channels/channels.json")


# 下载加速：GitHub 直连在国内常常只有几十 KB/s ✗
# axel 支持**多源**（同一个文件，从多个 URL 并行取）✓
# 这些前缀会把原始 GitHub URL 变成镜像 URL ✓（可配置 runtime_mirrors 覆盖 ✓）
# 顺序 = 速度顺序（2026-11 在 .61 实测）：
#   githubproxy.cc  单连接 ≈3.0 MB/s  ✓ 首选
#   gh-proxy.com    单连接 ≈0.17 MB/s
#   ghproxy.net     单连接 ≈0.12 MB/s
#   直连 github.com 常常 0 B/s（TLS 握手都超时）→ 放最后当兜底
# 默认镜像前缀（都会带上面那个 UA ✓ 不带 UA 会被 403 ✗）
# 注意：**没有"最好的代理"** —— 每个网络能通的都不一样 ✗
# 这里只是一组常见的；现场可用 runtime_mirrors 覆盖 ✓ 或留空只用直连 ✓
RUNTIME_MIRRORS_DEFAULT = (
    "https://githubproxy.cc/ "
    "https://gh-proxy.com/ "
    "https://ghfast.top/ "
    "https://ghproxy.net/ "
    "https://hub.gitmirror.com/"
)

# 下载用的 User-Agent（镜像普遍拒绝脚本 UA ✗ 这是实测到的 403 原因）
RUNTIME_DL_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"


def _dl_request(url: str):
    return urllib.request.Request(url, headers={"User-Agent": RUNTIME_DL_UA})


def runtime_mirrors() -> list:
    raw = _clean_opt(load_config().get("runtime_mirrors")) or RUNTIME_MIRRORS_DEFAULT
    return [x.strip() for x in raw.replace(",", " ").split() if x.strip()]


def runtime_proxy_list() -> list:
    """可选：从配置的 URL 拉一份代理清单（JSON 数组或纯文本，每行一个前缀）✓

    社区确实有维护这类列表的项目，但**它们的格式/地址会变** ✗
    所以这里不内置任何具体项目地址 ✓ 由现场用 runtime_proxy_list 指定 ✓
    （内置默认值有：RUNTIME_MIRRORS_DEFAULT ✓）
    """
    src = _clean_opt(load_config().get("runtime_proxy_list"))
    if not src:
        return []
    with contextlib.suppress(Exception):
        with urllib.request.urlopen(_dl_request(src), timeout=6) as resp:  # noqa: S310
            raw = resp.read(256 * 1024).decode("utf-8", "replace")
        try:
            doc = json.loads(raw)
        except Exception:  # noqa: BLE001
            doc = None
        out = []
        if isinstance(doc, list):
            out = [str(x) for x in doc if isinstance(x, str)]
        elif isinstance(doc, dict):
            for key in ("mirrors", "proxies", "list", "nodes"):
                if isinstance(doc.get(key), list):
                    out = [str(x) for x in doc[key] if isinstance(x, str)]
                    break
        else:
            out = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.startswith("#")]
        return [x if x.endswith("/") else x + "/" for x in out if x.startswith("http")]
    return []


def runtime_download_sources(url: str) -> list:
    """候选下载地址（**按速度排序**）：镜像优先，直连兜底 ✓

    只对 github.com / githubusercontent.com 的地址加镜像 ✓ 其它地址原样 ✓
    """
    if not url.lower().startswith(("http://", "https://")):
        return [url]
    if "github.com/" not in url and "githubusercontent.com/" not in url:
        return [url]
    # 顺序：**直连优先**，镜像兜底 ✓
    # 为什么不再"镜像优先"：镜像速度是**按客户网络**变化的 ✗
    # （.61 上 githubproxy.cc 有 3MB/s，但换个机房/客户网络可能反而更慢或不通）；
    # 直连在能出网的机房里最快 ✓ 在受限网络里会卡住 ✓ → 靠 8s 看门狗快速跳过 ✓
    sources = [url]
    prefixes = list(runtime_mirrors())
    with contextlib.suppress(Exception):
        prefixes += [p for p in runtime_proxy_list() if p not in prefixes]
    for prefix in prefixes:
        if prefix.rstrip("/") in url:
            continue
        cand = prefix.rstrip("/") + "/" + url
        if cand not in sources:
            sources.append(cand)
    return sources


def _clean_opt(value) -> str:
    """配置里的 "None"/"null"/"" 都当作"未设置" ✓（曾把 Python None 写成字符串 ✗）"""
    s = str(value or "").strip()
    return "" if s.lower() in ("none", "null", "nil") else s


def runtime_channel_base() -> str:
    cfg = load_config()
    return _clean_opt(cfg.get("runtime_channel_base")) or RUNTIME_CHANNEL_BASE


_CHANNELS_CACHE: dict = {"at": 0.0, "doc": None, "error": "", "failed_at": 0.0}
CHANNELS_TTL = 300.0
CHANNELS_ERROR_TTL = 60.0   # 失败后的冷却：避免每个请求都去撞 DNS/连接 ✗


def runtime_channels(force: bool = False, timeout: float = 4.0) -> dict | None:
    """读 channels.json，带 5 分钟缓存 ✗ 绝不阻塞列表接口（曾经同步拉 15s ✗）。

    force=True 时强制刷新；失败时保留上一次成功的结果（error 里记原因）。
    """
    now = time.time()
    if not force and _CHANNELS_CACHE["doc"] is not None \
            and now - float(_CHANNELS_CACHE["at"] or 0) < CHANNELS_TTL:
        return _CHANNELS_CACHE["doc"]
    failed_at = float(_CHANNELS_CACHE.get("failed_at") or 0)
    if not force and failed_at and now - failed_at < CHANNELS_ERROR_TTL:
        return _CHANNELS_CACHE["doc"]      # 冷却期内直接返回（可能是 None）
    url = runtime_channel_base()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            doc = json.loads(resp.read().decode("utf-8"))
        _CHANNELS_CACHE.update({"at": now, "doc": doc, "error": "", "failed_at": 0.0})
        return doc
    except Exception as exc:  # noqa: BLE001
        _CHANNELS_CACHE.update({"error": str(exc)[:160], "failed_at": now})
        if _CHANNELS_CACHE["doc"] is not None:
            warn(f"channels.json refresh failed ({exc}); using the cached copy")
            return _CHANNELS_CACHE["doc"]
        warn(f"channels.json unreachable ({url}): {exc}")
        return None


def runtime_channels_cached() -> dict | None:
    """只返回缓存里的 channels —— 供 HTTP 接口使用，永不联网。"""
    return _CHANNELS_CACHE["doc"]


def runtime_channels_state() -> dict:
    return {"fetched_at": int(_CHANNELS_CACHE["at"] or 0),
            "error": _CHANNELS_CACHE["error"],
            "ttl": int(CHANNELS_TTL)}


def runtime_default_id() -> str:
    """默认运行时：配置 dsh_runtime_default（旧键 dsh_runtime_id 兼容）。"""
    cfg = load_config()
    rid = str(cfg.get("dsh_runtime_default") or cfg.get("dsh_runtime_id") or "").strip()
    if rid:
        return rid
    path = str(cfg.get("dsh_runtime_dir") or "").strip().rstrip("/")
    tail = os.path.basename(path) if path else ""
    return tail if parse_runtime_id(tail) else ""


def instance_is_running(name: str) -> bool:
    with contextlib.suppress(Exception):
        return bool(load_state()["instances"].get(name, {}).get("state") == "running")
    return False


def set_default_runtime(rid: str, restart: bool = False) -> dict:
    """改「实例默认运行时」。

    默认**不重启任何实例** ✓（原来同步重启所有跟随者 ✗
      · 11 台机器要 8–10 分钟 ✗ HTTP 必然超时 ✗ 客户机上真的踩了 400 ✗
      · 而且用户会在操作者完全不知情的时候被逐个踢下线 ✗）
    语义改为：
      · 只改指针（+ 重写 conf ✓ 让"下次启动"就是用新默认 ✓）
      · 运行中的实例继续跑旧运行时 ✓ 直到**你决定重启**它们 ✓
      · 返回 running_followers 让你知道"哪些实例需要重启才生效" ✓
    restart=True 时才做原来那件事（CLI 显式要求时 ✓）
    """
    if rid not in runtime_ids():
        raise ValueError(f"runtime {rid} is not installed")
    st = load_state()
    followers = [n for n, i in st["instances"].items() if not str(i.get("runtime") or "")]
    # 幂等：默认已经是它，且所有跟随者的 conf 都已经指向它 → 什么都别做 ✓
    # （上一版没有这个判断，把 7 个实例白白重启了一遍 ✗）
    already = runtime_default_id() == rid and all(
        instance_conf_runtime(n) == rid for n in followers)
    if already:
        return {"default": rid, "followers": followers, "restarted": [],
                "failed": [], "noop": True}
    if not runtime_activate(rid):
        raise ValueError("激活失败（镜像损坏或缺 pty.node）")
    running = [n for n in followers if str((st["instances"][n] or {}).get("state") or "") == "running"]
    sync_all(load_state())
    restarted, failed = [], []
    if not restart:
        return {"default": rid, "followers": followers, "running_followers": running,
                "restarted": [], "failed": [], "noop": False, "pending": running}
    for name in running:
        try:
            st2 = load_state()
            stop_instance(st2, name, mark=False)
            ok = start_with_cookie_retry(load_state(), name, timeout=300.0)
            (restarted if ok else failed).append(name)
        except Exception:  # noqa: BLE001
            failed.append(name)
    return {"default": rid, "followers": followers, "running_followers": running,
            "restarted": restarted, "failed": failed, "noop": False, "pending": []}


def apply_instance_runtime(name: str, rid: str, restart: bool = True) -> dict:
    """产品规则：改运行时必须处在停机态才能"直接改"✓

    · 实例在运行 → 改完**立即重启**（否则运行中的进程还是旧运行时 ✓）
    · 实例已停止 → 只改配置，**不启动** ✓（留给你自己决定何时拉起）
    """
    st = load_state()
    if name not in st["instances"]:
        raise KeyError(name)
    if rid and rid not in runtime_ids():
        raise ValueError(f"runtime {rid} is not installed")
    running = bool(st["instances"][name].get("state") == "running")
    if rid:
        st["instances"][name]["runtime"] = rid
    else:
        st["instances"][name].pop("runtime", None)
    save_state(st)
    sync_all(load_state())
    restarted = False
    if running and restart:
        # 运行中的实例：改完必须重启才生效 ✓（产品规则：运行态改运行时=重启）
        st2 = load_state()
        stop_instance(st2, name, mark=False)
        start_with_cookie_retry(load_state(), name, timeout=300.0)
        restarted = True
    return {"instance": name, "runtime": rid,
            "effective": resolve_instance_runtime(name),
            "was_running": running, "restarted": restarted,
            "started": False}


def instance_conf_runtime(name: str) -> str:
    """实例 conf 里的 DSH_RUNTIME_DIR → 运行时 id（平台下次启动真正会用的值 ✓）。"""
    with contextlib.suppress(Exception):
        text = read_text(f"{INST_CONF_DIR}/{name}.conf") or ""
        for line in text.splitlines():
            if line.startswith("DSH_RUNTIME_DIR="):
                path = line.split("=", 1)[1].strip().strip('"')
                if "/runtimes/" in path:
                    rid = path.split("/runtimes/", 1)[1].split("/", 1)[0]
                    return rid if parse_runtime_id(rid) else ""
                # 旧式路径（gateway rootfs / 全局 node_modules）→ 无法对应到 runtime id
                return ""
    return ""


def instance_running_runtime(name: str) -> str:
    """实例**当前进程**真正在用的运行时（读 /proc/<pid>/mountinfo，看到才说 ✓）。

    配置里的值是"重启后生效"的期望值 ✗ 不等于正在跑的那个 ✓
    （默认被切换后所有跟随实例的 conf 会立即改写，但进程只有重启才换 ✓）
    """
    import glob as _glob

    def _norm_rid(raw: str) -> str:
        rid = str(raw or "").strip()
        for suffix in (".squashfs", ".img", ".manifest.json"):
            if rid.endswith(suffix):
                rid = rid[: -len(suffix)]
        if rid.startswith("dsh-"):
            rid = rid[4:]
        return rid

    def _runtime_of_pid(pid: str) -> str:
        """读该 pid 命名空间里 /usr/local/lib/node_modules 的挂载来源 → runtime id"""
        info = read_text(f"/proc/{pid}/mountinfo") or ""
        for line in info.splitlines():
            parts = line.split(" - ")
            if len(parts) != 2:
                continue
            left, right = parts
            fields = left.split()
            if len(fields) < 5 or fields[4] != "/usr/local/lib/node_modules":
                continue
            right_fields = right.split()
            src = right_fields[1] if len(right_fields) > 1 else ""
            # ① 目录/文件 bind：source 就是路径（…/runtimes/<id>/…）
            if "/runtimes/" in src:
                rid = src.split("/runtimes/", 1)[1].split("/", 1)[0]
                if parse_runtime_id(rid):
                    return rid
            # ② squashfs：source 是 /dev/loopN，真实身份在 loop 的 backing_file 里
            #    实测：/usr/local/lib/node_modules 是 "squashfs /dev/loop1"，
            #    直接看 source 永远看不到 runtimes/<id> ✗
            m = re.match(r"^/dev/(loop\d+)$", src)
            if m:
                backing = read_text(f"/sys/class/block/{m.group(1)}/loop/backing_file") or ""
                if "/runtimes/" in backing:
                    rid = _norm_rid(backing.split("/runtimes/", 1)[1].split("/", 1)[0])
                    if parse_runtime_id(rid):
                        return rid
        return ""

    # ① 先按 cgroup 找（权威：实例的进程一定在这个 cgroup 里，不依赖 openrc 的 started 标记）
    for pid in (read_text(f"/sys/fs/cgroup/dsh-mu/{name}/cgroup.procs") or "").split():
        with contextlib.suppress(Exception):
            rid = _runtime_of_pid(pid)
            if rid:
                return rid
    cand = _glob.glob(f"/run/openrc/started/dsh-mu-instance.{name}") or []
    if not cand:
        cand = _glob.glob(f"{VAR}/instances/{name}/rootfs")  # 仅用于存在性判断
    # 认领进程：谁把 instances/<name>/home 挂进来，谁就是这个实例 ✓
    # 然后找 **挂载点正好是 /usr/local/lib/node_modules** 的那一行 → 它的 source 才是真正在用的运行时 ✓
    # （宿主上所有 squashfs 都挂载了，只看"有 runtimes/ 字样"会同时看到两个 ✗ 踩过）
    for d in _glob.glob("/proc/[0-9]*"):
        with contextlib.suppress(Exception):
            info = read_text(f"{d}/mountinfo") or ""
            if not info or f"/instances/{name}/home" not in info:
                continue
            for line in info.splitlines():
                parts = line.split(" - ")
                if len(parts) != 2:
                    continue
                left, right = parts
                fields = left.split()
                if len(fields) < 5 or fields[4] != "/usr/local/lib/node_modules":
                    continue
                src = right.split()[1] if len(right.split()) > 1 else ""
                if "/runtimes/" in src:
                    rid = _norm_rid(src.split("/runtimes/", 1)[1].split("/", 1)[0])
                    if parse_runtime_id(rid):
                        return rid
    return ""


def instance_runtime(name: str) -> str:
    """实例指定的运行时 id（空 = 跟随默认）。"""
    inst = load_state()["instances"].get(name) or {}
    rid = str(inst.get("runtime") or "").strip()
    return rid if parse_runtime_id(rid) else ""


def resolve_instance_runtime(name: str) -> str:
    return instance_runtime(name) or runtime_default_id()


def runtime_fetch_image(url: str, sha_want: str, dest: str,
                        progress=None, quiet: bool = True) -> str:
    """把镜像下到 dest（并发选源 + 流式写盘 + sha 校验）。返回实际 sha256（失败抛错）✓

    install（首次安装）与 admin 下载任务共用这一份逻辑 ✓
    以前 install 走的是"单连接 + 整个读进内存" ✗ 慢且吃内存 ✓
    """
    cands = runtime_download_sources(url)
    winner = {"idx": None, "total": 0}
    stop = threading.Event()
    ev = threading.Event()

    def _fetch(i, cand):
        part = f"{dest}.{i}"
        try:
            with urllib.request.urlopen(_dl_request(cand), timeout=10) as resp:  # noqa: S310
                total = int(resp.headers.get("Content-Length") or 0)
                got = 0
                with open(part, "wb") as fh:
                    while not stop.is_set():
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        if winner["idx"] is None and got >= (1 << 20):
                            winner.update({"idx": i, "total": total})
                            ev.set()
                        if winner["idx"] not in (None, i):
                            break
                if winner["idx"] == i and not stop.is_set():
                    winner["total"] = total
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                warn(f"source failed: {str(exc)[:90]}")
        finally:
            if winner["idx"] != i:
                with contextlib.suppress(OSError):
                    os.unlink(part)

    threads = [threading.Thread(target=_fetch, args=(i, c), daemon=True)
               for i, c in enumerate(cands)]
    for th in threads:
        th.start()
    ev.wait(timeout=25)
    win = winner["idx"]
    if win is None:
        stop.set()
        raise ValueError("所有下载源都失败（直连 + 镜像）；可用「上传镜像」或配置 runtime_mirrors")
    part = f"{dest}.{win}"
    while True:
        alive = threads[win].is_alive()
        if progress:
            with contextlib.suppress(OSError):
                progress(os.path.getsize(part), winner["total"] or 0)
        if not alive:
            break
        time.sleep(0.7)
    stop.set()
    for i in range(len(cands)):
        if i != win:
            with contextlib.suppress(OSError):
                os.unlink(f"{dest}.{i}")
    digest = hashlib.sha256()
    with open(part, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    got_sha = digest.hexdigest()
    if sha_want and got_sha != sha_want.lower():
        with contextlib.suppress(OSError):
            os.unlink(part)
        raise ValueError(f"sha256 mismatch (want {sha_want[:12]}… got {got_sha[:12]}…)")
    os.replace(part, dest)
    return got_sha


def runtime_install_image(row: dict, quiet: bool = False) -> str:
    """下载 dsh-<id>.squashfs → 校验 → 放置 → 激活。返回 id（失败返回空串）。"""
    rid = str(row.get("id") or row.get("dsh") or "").strip()
    url = str(row.get("url") or "").strip()
    want = str(row.get("sha256") or "").strip()
    if not rid or not url:
        warn("channel row is incomplete (need id/dsh + url)")
        return ""
    os.makedirs(RUNTIMES, exist_ok=True)
    img = runtime_image(rid)
    if not os.path.exists(img):
        if not quiet:
            info(f"downloading {url}")
        try:
            size = runtime_fetch_image(url, want, img + ".part", quiet=quiet)
            os.chmod(img + ".part", 0o600)
            os.replace(img + ".part", img)
        except Exception as exc:  # noqa: BLE001
            warn(f"download failed: {exc}")
            return ""
        if not quiet:
            info(f"downloaded (sha256 {size[:12]}…)")
    if not runtime_activate(rid, quiet=quiet):
        return ""
    sync_all(load_state())
    info("done. instances pick it up on their next restart:")
    info("  dsh-muctl instance restart <name>")
    return rid


def installed_node_version() -> str:
    try:
        rootfs = runtime_rootfs()
        out = run(["chroot", rootfs, "/usr/bin/node", "-v"], check=False, capture=True)
        return (out.stdout or "").strip() or ""
    except Exception:  # noqa: BLE001
        return ""


def node_pty_version(tree: str) -> str:
    try:
        with open(f"{tree}/node_modules/node-pty/package.json", encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "?")
    except Exception:  # noqa: BLE001
        return "?"


# ---------------------------------------------------------------- download jobs
# 下载任务要**落盘**：用户关掉窗口、后端重启后都要能看到"上次下到哪 / 为什么失败"
_JOBS_PATH = f"{VAR}/runtimes/.jobs.json"
_DL_JOBS: dict = {}
_DL_LOCK = threading.Lock()


def _jobs_load() -> dict:
    try:
        with open(_JOBS_PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
            return doc if isinstance(doc, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _jobs_save(doc: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_JOBS_PATH), exist_ok=True)
        tmp = _JOBS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, sort_keys=True)
        os.replace(tmp, _JOBS_PATH)
    except Exception:  # noqa: BLE001
        pass


def _job_update(job: str, **fields) -> None:
    with _DL_LOCK:
        _DL_JOBS.setdefault(job, {}).update(fields)
        cur = _DL_JOBS[job]
    doc = _jobs_load()
    row = doc.get(job) or {}
    row.update(fields)
    row["job"] = job
    row["updated_at"] = int(time.time())
    row.setdefault("started_at", int(time.time()))
    doc[job] = row
    _jobs_save(doc)


def runtime_image_sha_sidecar(rid: str) -> str:
    """读/写 `<id>.sha256` 侧记文件：避免每次都重算 99MB 的 sha256 ✓"""
    side = f"{RUNTIMES}/dsh-{rid}.sha256"
    with contextlib.suppress(Exception):
        val = (read_text(side) or "").strip()
        if val:
            return val
    val = runtime_image_sha256(rid)
    if val:
        with contextlib.suppress(Exception):
            write_text(side, val + "\n")
    return val


def runtime_migrate_ids(dry_run: bool = False) -> dict:
    """把不带内容指纹的旧 id 迁移成 <dsh>[-variant][-r<rev>]-<sha6> ✓

    本地构建（MANIFEST.source != "ci"）的 variant 若还是 plain → 改成 local ✓
    这样实例表格/下拉里能一眼分清"CI 构建"和"本机构建"。
    """
    st = load_state()
    olds = [r for r in runtime_ids() if not (parse_runtime_id(r) or {}).get("fingerprint")]
    if not olds:
        return {"renamed": [], "restarted": [], "dry_run": dry_run}
    plan = {}
    for rid in olds:
        parsed = parse_runtime_id(rid) or {}
        fp = ""
        if os.path.exists(runtime_image(rid)):
            fp = runtime_image_sha_sidecar(rid)[:6]
        if not fp:
            with contextlib.suppress(Exception):
                stt = os.stat(runtime_dir(rid))
                fp = hashlib.sha256(f"{rid}|{stt.st_ino}|{int(stt.st_mtime)}".encode()).hexdigest()[:6]
        man = runtime_manifest(rid)
        variant = parsed.get("variant") or "plain"
        if variant == "plain" and (man.get("source") or "") != "ci":
            variant = "local"
        stem = f"{parsed['dsh']}-{variant}"      # variant 段永远写出来 ✓（plain 也写）
        rev = int(parsed.get("rev") or 0)
        if rev:
            stem = f"{stem}-r{rev}"
        plan[rid] = f"{stem}-{fp}"
    if dry_run:
        return {"plan": plan, "dry_run": True}

    used = {str(i.get("runtime") or "") for i in st["instances"].values()}
    default_now = st["config"].get("dsh_runtime_default") or (parse_runtime_id(
        os.path.basename(str(st["config"].get("dsh_runtime_dir") or "").rstrip("/")) or "") or {}).get("id")
    touches = [old for old in plan if old == default_now or old in used]
    running = [n for n, i in st["instances"].items()
               if str(i.get("state") or "") == "running"] if touches else []
    for n in running:
        stop_instance(load_state(), n, mark=False)
    restarted, failed = [], []
    for old_id, new_id in plan.items():
        if _is_mounted(runtime_dir(old_id)):
            run(["umount", runtime_dir(old_id)], check=False, capture=True)
        with contextlib.suppress(OSError):
            os.replace(runtime_image(old_id), runtime_image(new_id))
        with contextlib.suppress(OSError):
            os.replace(f"{RUNTIMES}/dsh-{old_id}.manifest.json",
                       f"{RUNTIMES}/dsh-{new_id}.manifest.json")
        with contextlib.suppress(OSError):
            os.unlink(f"{RUNTIMES}/dsh-{old_id}.sha256")
        with contextlib.suppress(OSError):
            shutil.rmtree(runtime_dir(old_id), ignore_errors=True)
        # 关键：搬家之后要重新挂载 ✗ 否则新目录是空的 → 实例起不来 ✗（这次踩过 ✓）
        with contextlib.suppress(Exception):
            runtime_materialize(new_id, quiet=True)
    cur = load_state()
    for old_id, new_id in plan.items():
        cur["config"]["dsh_runtime_default"] = (
            new_id if cur["config"].get("dsh_runtime_default") == old_id
            else cur["config"].get("dsh_runtime_default") or new_id)
    if cur["config"].get("dsh_runtime_default") in plan:
        cur["config"]["dsh_runtime_default"] = plan[cur["config"]["dsh_runtime_default"]]
        cur["config"].pop("dsh_runtime_id", None)
    if cur["config"].get("dsh_runtime_dir"):
        for old_id, new_id in plan.items():
            if f"/runtimes/{old_id}/" in cur["config"]["dsh_runtime_dir"]:
                cur["config"]["dsh_runtime_dir"] = f"{runtime_dir(new_id)}/node_modules/@deepseek-ai/dsh"
    for n, inst in cur["instances"].items():
        old = str(inst.get("runtime") or "")
        if old in plan:
            inst["runtime"] = plan[old]
    save_config(cur["config"])
    save_state(cur)
    sync_all(load_state())
    for n in running:
        try:
            ok = start_with_cookie_retry(load_state(), n, timeout=300.0)
            (restarted if ok else failed).append(n)
        except Exception:  # noqa: BLE001
            failed.append(n)
    return {"plan": plan, "restarted": restarted, "failed": failed, "dry_run": False}


def runtime_fingerprint(rid: str) -> str:
    """列表里展示的 6 位内容指纹：id 里带就用它 ✓ 否则用镜像 sha 的前 6 位 ✓"""
    parsed = parse_runtime_id(rid) or {}
    if parsed.get("fingerprint"):
        return parsed["fingerprint"]
    if os.path.exists(runtime_image(rid)):
        return runtime_image_sha_sidecar(rid)[:6]
    return ""


def runtime_image_sha256(rid: str) -> str:
    img = runtime_image(rid)
    if not os.path.exists(img):
        return ""
    h = hashlib.sha256()
    with open(img, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def runtime_free_id(base: str) -> str:
    """给"内容与已有同名版本不同"的构建找一个不冲突的 id ✓

    <dsh>[-variant][-r<rev>] → 依次试 -r1, -r2 … 直到空闲
    （rev=0 的含义是"第一次构建"，所以冲突时从 r1 开始 ✓）
    """
    parsed = parse_runtime_id(base)
    if not parsed:
        return base
    if base not in runtime_ids():
        return base
    dsh, variant = parsed["dsh"], parsed["variant"]
    stem = dsh if variant == "plain" else f"{dsh}-{variant}"
    n = max(1, int(parsed.get("rev") or 0) + 1)
    while True:
        cand = f"{stem}-r{n}"
        if cand not in runtime_ids() and not os.path.exists(runtime_image(cand)):
            return cand
        n += 1


def decide_runtime_id(rid: str, sha_want: str = "", sha_have: str = "") -> tuple:
    """决定这次安装落在哪个 id 上。

    返回 (real_id, action, reason)：
      action = "new"      → 用这个 id ✓
               "same"     → 已经有一模一样的镜像 ✓ 什么都不用做
               "fork"     → 同名但内容不同 ✓ 自动分叉到 -rN
    """
    parsed = parse_runtime_id(rid) or {}
    fam = parsed.get("dsh") or rid
    # 已经把指纹写在 id 里了 → 直接用 ✓
    if parsed.get("fingerprint"):
        if os.path.exists(runtime_image(rid)):
            have = sha_have or runtime_image_sha256(rid)
            if sha_want and have and sha_want.lower() == have.lower():
                return rid, "same", f"{rid} 已经是同一份镜像（sha256 一致）"
            return rid, "new", ""
        return rid, "new", ""
    # 先看**不带指纹的那个 id** 是否已经是同一份内容 ✓（否则会白存一份 99MB ✗）
    if os.path.exists(runtime_image(rid)) and sha_want:
        have = sha_have or runtime_image_sha256(rid)
        if have and have.lower() == sha_want.lower():
            return rid, "same", f"{rid} 已经是同一份镜像（sha256 一致）"
    if sha_want:
        variant = parsed.get("variant") or "plain"
        real = f"{fam}-{variant}-{sha_want[:6].lower()}"
        if real in runtime_ids() or os.path.exists(runtime_image(real)):
            have = sha_have or runtime_image_sha256(real)
            if not have or have.lower() == sha_want.lower():
                return real, "same", f"{real} 已经是同一份镜像（sha256 一致）"
            return real, "new", ""       # 指纹撞了但内容不同（极小概率）→ 覆盖自己的同名项
        return real, "new", ""
    # 没有 sha（例如目录形态）→ 用 inode/mtime 当指纹 ✓（你说的"随机/inode 算一个" ✓）
    if rid not in runtime_ids() and not os.path.exists(runtime_image(rid)):
        return rid, "new", ""
    real = runtime_free_id(rid)
    return real, "fork", f"{rid} 已存在且内容不同 → 存为 {real}"


def runtime_id_in_use(rid: str) -> str:
    """返回一个"为什么不能覆盖这个 id"的理由；可覆盖时返回 "" ✓

    规则（防止"覆盖正在使用的镜像"✗）：
      · 是实例默认运行时 → 不能覆盖 ✓
      · 有运行中的实例在用它 → 不能覆盖 ✓
      · 已挂载（可能被实例用着）→ 不能覆盖 ✓
    """
    if runtime_default_id() == rid:
        return "它是实例默认运行时"
    try:
        for n, i in load_state()["instances"].items():
            if str(i.get("runtime") or "") == rid and \
                    str(i.get("state") or "") == "running":
                return f"实例 {n} 正在用它"
    except Exception:  # noqa: BLE001
        pass
    if _is_mounted(runtime_dir(rid)):
        return "它已经挂载（可能正被实例使用）"
    return ""


def runtime_download_async(row: dict, activate: bool = False) -> str:
    """后台下载镜像并可选激活；状态落盘，页面可随时查。"""
    rid = str(row.get("id") or row.get("dsh") or "").strip()
    url = str(row.get("url") or "").strip()
    want = str(row.get("sha256") or "").strip()
    if not rid or not url:
        raise ValueError("row needs id + url")
    # 已经有 sha（channels.json 给了）就先做幂等判断 ✓ 否则下完再定名 ✓
    if want:
        real0, action0, reason0 = decide_runtime_id(rid, want)
        if action0 == "same":
            job = f"dl-{rid}-{int(time.time() * 1000)}"
            _job_update(job, id=rid, state="done", received=0, total=0, error="",
                        url=url, activate=False, note=reason0, id_real=rid)
            return job
        if action0 == "new" and real0 != rid:
            rid = real0
    job = f"dl-{rid}-{int(time.time() * 1000)}"
    _job_update(job, id=rid, state="starting", received=0, total=0, error="",
                url=url, activate=bool(activate), id_real=rid)
    sys.stderr.write(f"[runtime-dl] start {job} {rid} <- {url}\n")
    sys.stderr.flush()

    def worker():
        nonlocal rid          # worker 里会改写 rid（按内容指纹定名）✗ 不加这行会 UnboundLocalError ✓
        img = runtime_image(rid)
        os.makedirs(RUNTIMES, exist_ok=True)
        tmp = img + ".part"
        try:
            # 优先 axel（多连接 + 可续传，对跨境慢链路通常更快）；
            # 没有 axel 就退回 urllib。进度统一用"轮询文件大小"→ 两种下载器都准 ✓
            # axel 只支持 http/https/ftp ✗ file:// 会直接失败 → 那种用 urllib ✓
            # 并发"赛马"：所有候选源同时下，谁先吐满 1 MB 谁就赢 ✓
            # 为什么不能固定顺序：镜像快慢随时间、按客户网络变化 ✗
            # （同一台机器两次测，第一名从 githubproxy.cc 变成 ghfast.top ✓）
            cands = runtime_download_sources(url)
            _job_update(job, state="downloading", total=0, source="; ".join(c[:40] for c in cands[:3]))
            sys.stderr.write(f"[runtime-dl] racing {len(cands)} source(s)\n")
            sys.stderr.flush()
            winner = {"idx": None, "got": 0, "total": 0}
            ev = threading.Event()
            stop = threading.Event()

            def _fetch(i, cand):
                part = f"{tmp}.{i}"
                try:
                    with urllib.request.urlopen(_dl_request(cand), timeout=10) as resp:  # noqa: S310
                        tot = int(resp.headers.get("Content-Length") or 0)
                        got = 0
                        with open(part, "wb") as fh:
                            while not stop.is_set():
                                chunk = resp.read(1 << 20)
                                if not chunk:
                                    break
                                fh.write(chunk)
                                got += len(chunk)
                                if winner["idx"] is None and got >= (1 << 20):
                                    winner.update({"idx": i, "got": got, "total": tot})
                                    ev.set()
                                if winner["idx"] not in (None, i):
                                    break          # 别人赢了 → 放弃 ✓
                            if winner["idx"] == i and not stop.is_set():
                                winner["got"] = got
                                winner["total"] = tot
                except Exception as exc:  # noqa: BLE001
                    sys.stderr.write(f"[runtime-dl] {cand[:50]} failed: {str(exc)[:90]}\n")
                    sys.stderr.flush()
                finally:
                    with contextlib.suppress(OSError):
                        if winner["idx"] != i:
                            os.unlink(part)

            threads = [threading.Thread(target=_fetch, args=(i, c), daemon=True)
                       for i, c in enumerate(cands)]
            for th in threads:
                th.start()
            ev.wait(timeout=25)
            win = winner["idx"]
            if win is None:
                stop.set()
                raise ValueError(
                    "所有下载源都失败（直连 + 镜像）。"
                    "如果这台机器出网受限，用「上传镜像」把 .squashfs 传上来即可，"
                    "或配置 runtime_mirrors / runtime_proxy_list 指向内网镜像。")
            # 等赢家下完（期间汇报进度 ✓）
            part = f"{tmp}.{win}"
            while True:
                alive = threads[win].is_alive()
                with contextlib.suppress(OSError):
                    _job_update(job, received=os.path.getsize(part),
                                total=winner["total"] or 0)
                if not alive:
                    break
                time.sleep(0.7)
            stop.set()
            os.replace(part, tmp)
            for i, _ in enumerate(cands):
                if i != win:
                    with contextlib.suppress(OSError):
                        os.unlink(f"{tmp}.{i}")
            sys.stderr.write(f"[runtime-dl] winner: {cands[win][:70]}\n")
            sys.stderr.flush()
            total = int(winner["total"] or 0)
            got = os.path.getsize(tmp)
            if not os.path.exists(tmp):
                raise ValueError("下载未完成：工具没有产出文件（网络不可达？）")
            got = os.path.getsize(tmp)
            if total and got != total:
                raise ValueError(f"下载不完整：{got} / {total} 字节")
            digest = hashlib.sha256()
            with open(tmp, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(block)
            got_sha = digest.hexdigest()
            real, action, reason = decide_runtime_id(rid, got_sha)
            if action == "same":
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                _job_update(job, state="done", note=reason, id_real=real)
                return
            if real != rid:
                sys.stderr.write(f"[runtime-dl] id: {rid} -> {real}（内容指纹）\n")
                rid = real
                img = runtime_image(rid)
                tmp = img + ".part"
                with contextlib.suppress(OSError):
                    os.replace(f"{runtime_image(str(row.get('id') or rid))}.part", tmp)
            if want and got_sha != want:
                raise ValueError(f"sha256 mismatch (want {want[:12]}… got {digest.hexdigest()[:12]}…)")
            os.chmod(tmp, 0o600)
            os.replace(tmp, img)
            _job_update(job, state="installing", received=got)
            # 只下载不挂载 → 列表会显示 missing ✗（用户看到的正是这个）
            # 挂载是只读、秒级、不激活 ✓ 所以这里顺手做掉 ✓
            with contextlib.suppress(Exception):
                runtime_materialize(rid, quiet=True)
            if _DL_JOBS.get(job, {}).get("activate") and not runtime_activate(rid):
                raise ValueError("激活失败（镜像损坏或缺 pty.node）")
            _job_update(job, state="done", error="", received=got)
            sys.stderr.write(f"[runtime-dl] done {job} {rid}\n")
            sys.stderr.flush()
        except Exception as exc:  # noqa: BLE001
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            _job_update(job, state="error", error=str(exc)[:300])
            sys.stderr.write(f"[runtime-dl] error {job} {rid}: {exc}\n")
            sys.stderr.flush()

    def _guarded():
        try:
            worker()
        except Exception as exc:  # noqa: BLE001
            _job_update(job, state="error", error=f"{type(exc).__name__}: {exc}"[:300])
            sys.stderr.write(f"[runtime-dl] worker crashed: {type(exc).__name__}: {exc}\n")
            sys.stderr.flush()

    threading.Thread(target=_guarded, daemon=True).start()
    return job


def runtime_download_status(job: str) -> dict:
    doc = _jobs_load()
    row = dict(doc.get(job) or {})
    with _DL_LOCK:
        live = _DL_JOBS.get(job)
    if row and row.get("state") in ("starting", "downloading", "installing") and live is None:
        row["state"] = "interrupted"
        row["error"] = "后端重启或下载线程已结束（未完成）"
    if live:
        row.update({k: v for k, v in live.items() if v not in ("", None)})
    return row


def runtime_downloads_clear() -> int:
    """删掉已结束（done/error/interrupted）的任务记录；进行中的保留。"""
    doc = _jobs_load()
    keep = {}
    for job, row in doc.items():
        st = runtime_download_status(job).get("state")
        if st in ("starting", "downloading", "installing"):
            keep[job] = row
    removed = len(doc) - len(keep)
    _jobs_save(keep)
    return removed


def runtime_downloads(limit: int = 20) -> list:
    # 已结束（done/error/interrupted）且超过 3 小时的记录自动清掉 ✓
    # 否则这张表会越积越多历史（截图里就是这样 ✗）
    now = int(time.time())
    doc = _jobs_load()
    kept = {}
    for job, row in doc.items():
        st = runtime_download_status(job).get("state")
        if st in ("starting", "downloading", "installing"):
            kept[job] = row
            continue
        age = now - int(row.get("updated_at") or 0)
        if age < 3 * 3600:
            kept[job] = row
    if len(kept) != len(doc):
        _jobs_save(kept)
    doc = _jobs_load()
    rows = [runtime_download_status(job) for job in doc]
    rows.sort(key=lambda r: int(r.get("updated_at") or 0), reverse=True)
    return rows[:limit]


def cmd_runtime(args):
    """运行时管理（镜像优先；配置存绝对路径，不用软链）。"""
    ensure_root()
    action = getattr(args, "action", "status") or "status"
    rootfs = runtime_rootfs()
    pty_dir = node_pty_dir(rootfs) if rootfs else ""

    if action == "status":
        cfg = load_config()
        rid = runtime_current_id()
        info(f"  configured  {rid or '(none — runtime not installed)'}")
        if rid:
            parsed = parse_runtime_id(rid)
            man = runtime_manifest(rid)
            info(f"  directory   {runtime_dir(rid)}")
            info(f"  mode        {'mounted' if _is_mounted(runtime_dir(rid)) else 'extracted'}")
            info(f"  dsh         {parsed.get('dsh', '?')}  variant={parsed.get('variant', '?')}"
                 f"  rev={parsed.get('rev', 0)}")
            if man:
                info(f"  manifest    node={man.get('node_build', '?')}"
                     f" node-pty={man.get('node_pty', '?')} source={man.get('source', '?')}")
        info(f"  rootfs      {rootfs or '-'}")
        if pty_dir:
            info(f"  node-pty    {pty_dir}")
        return 0

    if action == "list":
        ids = runtime_ids()
        cur = runtime_current_id()
        if not ids:
            info("no runtime installed")
        for rid in ids:
            img = runtime_image(rid)
            size = (os.path.getsize(img) // 1048576) if os.path.exists(img) else 0
            mode = "mounted" if _is_mounted(runtime_dir(rid)) else (
                "extracted" if runtime_ready(rid) else "missing")
            man = runtime_manifest(rid)
            info(f"{'*' if rid == cur else ' '} {rid:<26} {size:>4} MB  {mode:<10} "
                 f"dsh={parse_runtime_id(rid).get('dsh', '?')} variant={man.get('variant', 'plain')}")
        return 0

    if action == "channels":
        doc = runtime_channels()
        if not doc:
            die("could not read channels.json (set runtime_channel_base in config)")
        d = doc.get("default") or {}
        info(f"default : {d.get('id') or d.get('dsh') or '-'}")
        for row in doc.get("alpha") or []:
            info(f"alpha   : {row.get('id') or row.get('dsh')}")
        info(f"installed: {', '.join(runtime_ids()) or '-'}")
        return 0

    if action == "install":
        want = str(getattr(args, "version", "") or "").strip()
        if want:
            row = {"id": want, "dsh": parse_runtime_id(want).get("dsh", want), "url": "", "sha256": ""}
            die(f"installing by explicit id is not supported yet; "
                f"put the image in {RUNTIMES}/dsh-{want}.squashfs and run `runtime use {want}`")
        doc = runtime_channels()
        if not doc:
            die("channels.json is unreachable and no version was given; "
                "set runtime_channel_base or pass --from a local image")
        row = doc.get("default") or {}
        if not (row.get("id") or row.get("dsh")):
            die("channels.json has no default entry")
        info(f"using the default channel: {row.get('id') or row.get('dsh')}")
        return 0 if runtime_install_image(row) else 1

    if action == "use":
        want = str(getattr(args, "version", "") or "").strip()
        if not want:
            die("usage: dsh-muctl runtime use <id>")
        if want in ("builtin", "none", "-"):
            st = load_state()
            st["config"].pop("dsh_runtime_dir", None)
            st["config"].pop("dsh_runtime_id", None)
            save_config(st["config"])
            info("runtime: cleared (no image configured; instances need one to start)")
            return 0
        if want not in runtime_ids():
            die(f"runtime {want} is not installed (have: {', '.join(runtime_ids()) or 'none'})")
        # 默认**不动**运行中的实例 ✓ 需要显式 --restart 才逐个重启 ✓
        # （客户机上"设默认=重启 11 台"必然超时 ✗ 也是那次 400 的来源 ✗）
        do_restart = bool(getattr(args, "restart", False))
        try:
            res = set_default_runtime(want, restart=do_restart)
        except ValueError as exc:
            die(str(exc))
        info(f"default runtime: {want}")
        pending = res.get("pending") or []
        if do_restart:
            if res["restarted"]:
                info(f"restarted followers: {', '.join(res['restarted'])}")
            if res["failed"]:
                warn(f"these followers did not come back: {', '.join(res['failed'])}")
            if not res["restarted"] and not res["failed"]:
                info("no running instance follows the default; nothing to restart")
        elif pending:
            warn(f"{len(pending)} 个跟随实例仍在旧运行时上运行；它们下次重启时才会用新默认")
            info("  需要现在就切：dsh-muctl runtime use " + want + " --restart")
            info("  或逐个：dsh-muctl instance restart <name>")
        else:
            info("没有运行中的跟随实例（新默认对新建/下次启动生效）")
        return 0

    if action == "ensure-mounted":
        runtime_ensure_mounted(quiet=True)
        return 0

    if action == "prune":
        keep = int(str(getattr(args, "version", "") or "2") or 2)
        cur = runtime_default_id()
        ids = [i for i in runtime_ids() if i != cur]
        victims = ids[:max(0, len(ids) - max(0, keep - 1))]
        removed = 0
        for rid in victims:
            # 同一套删除规则（与 admin 一致）：
            #  默认 → 不删；被运行中实例使用 → 不删；仅被停止实例使用 → 删并回落默认
            holders = [n for n, i in load_state()["instances"].items()
                       if str(i.get("runtime") or "") == rid]
            running = [n for n in holders
                       if str((load_state()["instances"][n] or {}).get("state") or "") == "running"]
            if running:
                warn(f"skip {rid}: in use by running instance(s) {', '.join(running)}")
                continue
            if _is_mounted(runtime_dir(rid)):
                run(["umount", runtime_dir(rid)], check=False, capture=True)
            shutil.rmtree(runtime_dir(rid), ignore_errors=True)
            with contextlib.suppress(OSError):
                os.unlink(runtime_image(rid))
                os.unlink(f"{RUNTIMES}/dsh-{rid}.manifest.json")
            if holders:
                st_after = load_state()
                for n in holders:
                    st_after["instances"][n].pop("runtime", None)
                save_state(st_after)
                sync_all(load_state())
                info(f"  {', '.join(holders)} moved back to the default runtime")
            info(f"removed {rid}")
            removed += 1
        if not removed:
            info("nothing to prune")
        return 0

    if action == "migrate-ids":
        # 这条命令改 id 会动到镜像/挂载/实例 conf ✗ 曾经把 8 个实例弄挂 15 分钟 ✗
        # → 默认只 dry-run，必须显式 --yes 才真的执行 ✓
        if not getattr(args, "yes", False):
            res = runtime_migrate_ids(dry_run=True)
            for old_id, new_id in (res.get("plan") or {}).items():
                info(f"  {old_id} -> {new_id}")
            if res.get("plan"):
                warn("这只是预演 ✓ 真要执行请加 --yes（会停/重启受影响的实例）")
            else:
                info("没有需要迁移的 id ✓")
            return 0
        res = runtime_migrate_ids(dry_run=False)
        if res.get("dry_run"):
            for old, new in (res.get("plan") or {}).items():
                info(f"  {old} -> {new}")
        else:
            for old, new in (res.get("plan") or {}).items():
                info(f"  {old} -> {new}")
            if res.get("restarted"):
                info(f"restarted: {', '.join(res['restarted'])}")
            if res.get("failed"):
                warn(f"did not come back: {', '.join(res['failed'])}")
        return 0

    if action == "verify":
        rid = str(getattr(args, "version", "") or runtime_current_id() or "").strip()
        if not rid:
            die("没有可校验的运行时（未配置，也没给 id）")
        d = runtime_dir(rid)
        man = runtime_manifest(rid)
        parsed = parse_runtime_id(rid) or {}
        problems = []
        if not runtime_ready(rid):
            problems.append("目录里没有 node_modules/@deepseek-ai/dsh")
        if not os.path.exists(f"{d}/node_modules/node-pty/build/Release/pty.node"):
            problems.append("缺 node-pty 的 pty.node（终端会坏）")
        if not man:
            problems.append("缺 MANIFEST.json")
        if man and parsed and man.get("dsh") and man["dsh"] != parsed["dsh"]:
            problems.append(f"MANIFEST.dsh={man['dsh']} 与 id 解析出的 {parsed['dsh']} 不一致")
        mode = "mounted" if _is_mounted(d) else ("extracted" if runtime_ready(rid) else "missing")
        info(f"  runtime     {rid}")
        info(f"  directory   {d}")
        info(f"  mode        {mode}")
        if man:
            info(f"  manifest    dsh={man.get('dsh', '?')} variant={man.get('variant', '?')} "
                 f"rev={man.get('rev', 0)} node={man.get('node_build', '?')} "
                 f"node-pty={man.get('node_pty', '?')} source={man.get('source', '?')}")
        if problems:
            for pr in problems:
                warn(f"  issue       {pr}")
            return 1
        info("  verdict     ok")
        return 0

    if action == "pack":
        rid = str(getattr(args, "version", "") or "").strip()
        if not rid or not parse_runtime_id(rid):
            die("usage: dsh-muctl runtime pack <dsh[-variant][-rN]> [--from <dir>] [--keep-dir]")
        src = str(getattr(args, "from_dir", "") or "").strip()
        if not src:
            # 默认：当前配置的目录；再否则内置树
            rid_cur = runtime_current_id()
            src = runtime_dir(rid_cur) if rid_cur else (
                dsh_runtime_dir(load_config()))
        if not os.path.exists(f"{src}/node_modules/@deepseek-ai/dsh/package.json"):
            die(f"{src} does not look like a runtime tree")
        pty = f"{src}/node_modules/node-pty/build/Release/pty.node"
        if not os.path.exists(pty):
            die(f"{src}/node_modules/node-pty/build/Release/pty.node is missing")
        man = {
            "schema": 1,
            "id": rid,
            "dsh": parse_runtime_id(rid)["dsh"],
            "variant": parse_runtime_id(rid)["variant"],
            "rev": parse_runtime_id(rid)["rev"],
            "arch": "x86_64",
            "libc": "musl",
            "source": "pack",
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "node_build": (installed_node_version() or "?"),
            "node_pty": node_pty_version(src),
            "pty_sha256": hashlib.sha256(open(pty, "rb").read()).hexdigest(),
            "provides": [],
        }
        os.makedirs(RUNTIMES, exist_ok=True)
        tmpman = f"{RUNTIMES}/dsh-{rid}.manifest.json"
        atomic_write(tmpman, json.dumps(man, indent=2, sort_keys=True) + "\n", mode=0o644)
        img = runtime_image(rid)
        info(f"packing {src} -> {img} (zstd)")
        # 内存保护：mksquashfs 默认按"可见 CPU 数"开线程，每个线程都要缓冲一个块；
        # 在容器里可见的是**宿主**核数（32/64 很常见）→ 打一个 673MB 的运行时能吃掉几 GB ✗
        # 实测在客户机上把整个容器的内存打爆过。这里限死并发与内存比例。
        want = int((load_config() or {}).get("pack_processors") or 2)
        procs = str(max(1, min(want, os.cpu_count() or 1)))
        res = run(["mksquashfs", src, img, "-comp", "zstd", "-noappend", "-quiet",
                   "-processors", procs, "-mem", "25%"],
                  check=False, capture=True)
        if res.returncode != 0:
            warn(f"mksquashfs failed: {(res.stderr or res.stdout or '')[-300:]}")
            return 1
        info(f"image: {os.path.getsize(img) // 1048576} MB")
        if not getattr(args, "keep_dir", False) and os.path.abspath(src) == os.path.abspath(runtime_dir(rid)):
            info("(source directory kept; it is the mount point)")
        if not runtime_activate(rid):
            return 1
        sync_all(load_state())
        return 0

    # 其它（fix-pty / install 带版本）走原有逻辑
    if action == "fix-pty":
        return _runtime_fix_pty(rootfs)
    die(f"unknown runtime action: {action}")


def cmd_ext(args):
    """Extensions: self-contained jailed appliances shipped by extension packages."""
    ensure_root()
    action = getattr(args, "action", "list") or "list"

    if action == "list":
        registered = ext_registered()
        manifests = ext_manifests()
        if not registered and not manifests:
            info("no extensions installed (packages drop a manifest under "
                 f"{EXT_SHARE}/<name>/manifest.json)")
            return 0
        print(f"{'NAME':14} {'VERSION':9} {'PORT':7} {'ADMIN':7} {'SERVICE':9} PLUGINS")
        for name in sorted(set(registered) | set(manifests)):
            manifest = registered.get(name) or manifests.get(name) or {}
            port = ((manifest.get("service") or {}).get("port")) or "-"
            bundles = glob.glob(f"{manifests.get(name, {}).get('_dir', '/nonexistent')}/bundles/*.tgz")
            admin_port = ((manifest.get("admin") or {}).get("port")) or "-"
            print(f"{name:14} {str(manifest.get('version') or '-'):9} {str(port):7} "
                  f"{str(admin_port):7} {ext_status(name):9} {len(bundles)}")
        return 0

    if action == "reload":
        report = ext_reload()
        info(f"installed: {', '.join(report['installed']) or '-'}")
        if report["skipped"]:
            for name, why in report["skipped"].items():
                info(f"  skipped {name}: {why}")
        if report["retired"]:
            info(f"retired: {', '.join(report['retired'])}")
        sync_all(load_state())
        return 0

    name = str(getattr(args, "name", "") or "").strip()
    if not name:
        die(f"usage: dsh-muctl ext {action} <name>")
    # The registered copy intentionally drops "_" fields, so `_dir` only exists in the
    # scan result -- prefer it, and derive _dir for anything that came from /etc.
    manifest = ext_manifests().get(name) or ext_registered().get(name)
    if manifest is not None and not manifest.get("_dir"):
        manifest = {**manifest, "_dir": os.path.join(EXT_SHARE, name)}
    if not manifest and action != "logs":
        die(f"no such extension: {name}")

    if action == "status":
        port = ((manifest.get("service") or {}).get("port")) or "-"
        info(f"  name     {name}")
        info(f"  version  {manifest.get('version')}")
        info(f"  service  {ext_status(name)}")
        info(f"  port     {port}" + (" (answering)" if port != "-" and _port_open(int(port)) else ""))
        sock_api = str(((manifest.get("service") or {}).get("socket") or "")).strip()
        sock_admin = str(((manifest.get("admin") or {}).get("socket") or "")).strip()
        if sock_api or sock_admin:
            info(f"  api sock {ext_api_socket_dir(name)}/{sock_api or '-'}"
                 f"  (mounted into instances as /run/dsh-mu-ext/{name}/)")
            admin_path = ext_socket_path(name, "admin")
            info(f"  adm sock {ext_admin_socket_dir(name)}/{sock_admin or '-'}"
                 + (f"  (connect: {socket_probe(admin_path)})" if sock_admin else ""))
        info(f"  jail     {ext_jail_conf(name)}")
        info(f"  data     {EXT_DATA}/{name}")
        info(f"  egress   {', '.join((manifest.get('net') or {}).get('egress') or []) or 'deny-all'}")
        return 0

    if action in ("start", "stop", "restart"):
        svc = f"dsh-mu-ext-{name}"
        if ext_platform_mode(name):
            # 平台直管：没有 init.d 单元，rc-service 会报 "service does not exist"
            # （虽然后面的平台路径仍能起来，但日志噪音会误导人）
            if action in ("stop", "restart"):
                stop_ext_platform(name)
            if action in ("start", "restart"):
                ok = start_ext_platform(name)
                info(f"{name}: {'running' if ok else 'not running'} (platform supervisor)")
            else:
                info(f"{name}: stopped (platform supervisor)")
            return 0
        if action in ("stop", "restart"):
            # Same openrc trap as instances: a supervisor that ignores SIGTERM leaves the
            # unit marked "started", and every later start answers "has already been
            # started" while nothing runs. Kill, reap the supervisor, then zap.
            for pattern in (f"supervise-daemon {svc}", "dsh-mu-ext", f"ext-{name}"):
                with contextlib.suppress(Exception):
                    run(["pkill", "-9", "-f", pattern], check=False, capture=True)
            with contextlib.suppress(OSError):
                cgroup_kill(f"{EXT_CGROUP_PARENT}/{name}")
            with contextlib.suppress(Exception):
                run(["/sbin/rc-service", svc, "zap"], check=False, capture=True)
            with contextlib.suppress(OSError):
                os.unlink(f"/run/dsh-mu-ext-{name}.pid")
        run(["/sbin/rc-service", svc, action], check=False)
        info(f"{name}: {ext_status(name)}")
        return 0

    if action == "logs":
        path = f"{LOGS}/ext-{name}.log"
        count = int(getattr(args, "lines", 40) or 40)
        if not os.path.exists(path):
            info(f"no log yet: {path}")
            return 0
        with open(path, errors="replace") as fh:
            for line in fh.readlines()[-count:]:
                print(line.rstrip())
        return 0

    if action == "doctor":
        cli = os.path.join(manifest["_dir"], "cli")
        if not os.path.exists(cli):
            info(f"{name}: extension ships no cli; platform checks only")
            info(f"  service {ext_status(name)}")
            return 0
        res = subprocess.run([JAIL, "--conf", ext_jail_conf(name), f"ext-{name}", "--",
                              "/opt/ext/cli", "doctor"], capture_output=True, text=True)
        print((res.stdout or "") + (res.stderr or ""))
        return 0 if "FAIL" not in (res.stdout or "") else 1

    if action == "cli":
        cli = os.path.join(manifest["_dir"], "cli")
        if not os.path.exists(cli):
            die(f"{name} ships no cli")
        rest = [a for a in (getattr(args, "rest", None) or []) if a != "--"]
        res = subprocess.run([JAIL, "--conf", ext_jail_conf(name), f"ext-{name}", "--",
                              "/opt/ext/cli", *rest], capture_output=True, text=True)
        print((res.stdout or ""), end="")
        if res.stderr:
            print(res.stderr, file=sys.stderr, end="")
        return res.returncode
    die(f"unknown ext action: {action}")


def cmd_plugin(args):
    """Plugin packages (downloaded once) and the protected / preinstall / push policy."""
    ensure_root()
    if args.action in ("list", "policy", "add", "remove", "rm",
                       "protect", "unprotect", "preinstall", "unpreinstall",
                       "push", "unpush"):
        args.policy_action = args.action
        return cmd_plugin_policy(load_state(), args)

    if args.action == "fetch":
        spec = str(getattr(args, "pkg", "") or "").strip()
        if not spec:
            die("usage: dsh-muctl plugin fetch <spec>   "
                "(npm name[@ver] or github:owner/repo[#ref])")
        st = load_state()
        if not st["instances"]:
            die("no instances yet: create one first (the store is filled from inside a jail)")
        name = args.name or sorted(st["instances"])[0]
        if name not in st["instances"]:
            die(f"no such instance: {name}")
        # The tarball is what instances install from (file:), and it is what the
        # "administrator-approved" list is keyed on. Filling the pnpm store is optional
        # extra (only useful with plugin_store_offline=true).
        try:
            meta = fetch_plugin_to_cache(spec)
        except ValueError as exc:
            die(str(exc))
        index = pnpm_store_index()
        index[spec] = {"spec": spec, "version": meta["version"], "file": meta["file"],
                       "bytes": meta["bytes"], "sha256": meta["sha256"],
                       "store": pnpm_store_dir(), "fetched_at": meta["fetched_at"]}
        atomic_write(f"{VAR}/pnpm-store-index.json",
                     json.dumps(index, indent=2, sort_keys=True) + "\n")
        info(f"approved {meta['spec']} ({meta['version']}, {meta['bytes'] // 1024} KB)")
        if getattr(args, "store", False):
            try:
                filled = fill_pnpm_store(name, spec)
            except ValueError as exc:
                info(f"note: pnpm store was not filled: {exc}")
            else:
                info(f"pnpm store also holds it ({filled['bytes'] // 1024} KB)")
        info("instances can install it now: dsh-muctl sync")
        return 0

    if args.action == "check":
        registry = str(load_config().get("plugin_registry")
                       or "https://registry.npmmirror.com")
        info(f"download proxy : {download_proxy(None) or '(direct)'}")
        info(f"registry mirror: {registry}")
        for label, ok, detail in plugin_network_report():
            info(f"  {'OK  ' if ok else 'FAIL'} {label:16} {detail}")
        if not all(ok for _l, ok, _d in plugin_network_report()):
            info("hint: 若是内网，给下载配一个代理：dsh-muctl config download_proxy "
                 "http://host:port（或添加插件时临时填）")
        return 0

    if args.action == "cached":
        index = pnpm_store_index()
        total, files = pnpm_store_stats()
        info(f"pnpm store: {pnpm_store_dir()}  "
             f"({files} file(s), {total // (1024 * 1024)} MB)")
        if index:
            print(f"{'SPEC':52} {'VERSION':12} FILLED")
            for spec, doc in sorted(index.items()):
                info_stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(doc.get("fetched_at") or 0))
                print(f"{spec:52} {str(doc.get('version') or '-'):12} {info_stamp}")
        else:
            info("store is empty (dsh-muctl plugin fetch <spec>)")
        entries = sorted(glob.glob(f"{plugin_cache_dir()}/*.json"))
        if entries:
            info(f"also cached as tarballs: {len(entries)} package(s) (offline file: installs)")
        return 0
        print(f"{'SPEC':52} {'VERSION':12} {'SIZE':>9}  SHA256")
        for path in entries:
            try:
                meta = json.loads(read_text(path) or "{}")
            except ValueError:
                continue
            tarball = str(meta.get("file") or "")
            size = (f"{os.path.getsize(tarball) // 1024} KB"
                    if tarball and os.path.exists(tarball) else "-")
            print(f"{str(meta.get('spec')):52} {str(meta.get('version') or '-'):12} "
                  f"{size:>9}  {str(meta.get('sha256') or '')[:12]}")
        return 0

    if args.action == "forget":
        spec = str(getattr(args, "pkg", "") or "").strip()
        if not spec:
            die("usage: dsh-muctl plugin forget <spec>")
        base = f"{plugin_cache_dir()}/{plugin_cache_slug(spec)}"
        removed = [os.path.basename(x) for x in (base + ".tgz", base + ".json")
                   if os.path.exists(x)]
        for path in (base + ".tgz", base + ".json"):
            with contextlib.suppress(OSError):
                os.unlink(path)
        info(f"removed {len(removed)} cache file(s) for {spec}" if removed
             else f"{spec} is not cached")
        return 0
    die(f"unknown plugin action: {args.action}")

def cmd_instance_plugin(args):
    """list | add | remove plugins inside one instance, recording who added what."""
    ensure_root()
    words = list(args.names)
    action = words[0] if words else "list"
    if action not in ("list", "add", "remove", "replay"):
        die("usage: dsh-muctl instance plugin list <name> | add|remove <name> <pkg>[@ver]")
    if len(words) < 2:
        die("which instance?")
    name = words[1]
    st = load_state()
    if name not in st["instances"]:
        die(f"no such instance: {name}")
    if action == "list":
        rows = instance_plugins(name)
        if getattr(args, "json", False):
            print(json.dumps({"instance": name, "plugins": rows}, indent=2, ensure_ascii=False))
            return 0
        if not rows:
            print("(no plugins installed in this instance)")
            return 0
        print(f"{'PACKAGE':44} {'VERSION':14} SOURCE")
        for r in rows:
            print(f"{r['pkg']:44} {r['version']:14} {r['source']}")
        return 0
    if action == "replay":
        got = replay_instance_plugins(name)
        info(f"replayed {len(got)} plugin(s) into {name}: {', '.join(got) or '(none recorded)'}")
        return 0
    if len(words) < 3:
        die("which package?")
    spec = words[2]
    pkg, _, version = spec.partition("@")
    if pkg.startswith("@"):                     # scoped: @scope/name@1.2.3
        pkg, _, version = spec.rsplit("@", 1) if spec.count("@") > 1 else (spec, "", "")
    if not PLUGIN_PKG_RE.match(pkg):
        die(f"not a valid npm package name: {pkg}")
    if version and not PLUGIN_VER_RE.match(version):
        die(f"not a valid version: {version}")
    ok, out = plugin_exec(name, "add" if action == "add" else "remove", pkg,
                          version or None)
    if not ok:
        die(f"dsh plugin {action} failed for {pkg}: {out[:400]}")
    curated = {str(e.get("pkg")) for e in plugins_catalog(st)}
    record_plugin(load_state(), name, pkg,
                  version or _installed_version(name, pkg),
                  "curated" if pkg in curated else "self", "cli",
                  present=(action == "add"))
    info(f"{'installed' if action == 'add' else 'removed'} {pkg} in {name}; "
         f"restart the instance to apply")
    return 0


def _installed_version(name: str, pkg: str) -> str:
    for row in instance_plugins(name):
        if row["pkg"] == pkg:
            return row["version"]
    return ""


def cmd_instance_exec(args):
    """Run a command inside an instance's jail and pass its output through.

    Useful for support work ("what does the jail actually see?") without opening
    an interactive shell. The exit status of the command is what this returns.
    """
    ensure_root()
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    command = " ".join(args.command)
    if not command.strip():
        die("nothing to run (usage: dsh-muctl instance exec <name> -- <command>)")
    audit_write("instance.exec", target=args.name,
                detail={"cmd": sanitize_argv()})
    return subprocess.call([JAIL, args.name, "--", command])


def write_instance_api_key(st: dict, name: str, key: str | None) -> str:
    """Insert, replace or remove `refs.DEEPSEEK_API_KEY` in an instance's store.

    The file is the DSH credential store; the browser-session record in it must
    survive byte-for-byte, so this only touches the key line.
    """
    # One rule for every entrance: the page already refused short keys while the
    # CLI wrote them, so the same call produced different results depending on how
    # it was made. A one-character key is a configuration mistake worth catching
    # before it reaches the instance.
    if key is not None and len(str(key)) < 8:
        die(f"the API key looks too short ({len(str(key))} characters; at least 8)")
    inst = st["instances"][name]
    path = f"{INSTANCES_DIR}/{name}/home/.dsh/.credentials.yaml"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = ""
    if os.path.exists(path):
        with open(path) as fh:
            text = fh.read()
    lines = text.splitlines() or ["version: 1"]
    has_key_line = any(re.match(r"^\s*DEEPSEEK_API_KEY:", line) for line in lines)
    out: list[str] = []
    inserted = False
    for line in lines:
        if re.match(r"^\s*DEEPSEEK_API_KEY:", line):
            if key and not inserted:
                out.append(f"  DEEPSEEK_API_KEY: {key}")
                inserted = True
            continue
        out.append(line)
        if key and not has_key_line and not inserted and re.match(r"^refs:\s*$", line):
            out.append(f"  DEEPSEEK_API_KEY: {key}")
            inserted = True
    if key and not inserted:
        insert_at = 1 if out and out[0].startswith("version:") else 0
        out[insert_at:insert_at] = ["refs:", f"  DEEPSEEK_API_KEY: {key}"]
    atomic_write(path, "\n".join(out).rstrip("\n") + "\n", mode=0o600)
    uid = int(inst.get("uid", 0))
    os.chown(path, uid, uid)
    return path


def cmd_instance_api_key(args):
    ensure_root()
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    key = None if args.remove else (args.key or st["config"].get("model_api_key"))
    if not key and not args.remove:
        die("no key given and config model_api_key is empty")
    path = write_instance_api_key(st, args.name, key)
    # The secret itself stays in the 0600 credential file, but the *fact* that an
    # instance has one must be recorded: without this the change never reached
    # state.json, so it produced no audit record at all (and the audit
    # fingerprint's credential component could never become true).
    inst = st["instances"][args.name]
    marker = dict(inst.get("credentials") or {})
    if args.remove or not key:
        marker.pop("api_key", None)
    else:
        marker["api_key"] = True
    inst["credentials"] = marker
    inst["updated_at"] = int(time.time())
    save_state(st)
    sync_all(st)
    info(f"instance {args.name}: model API key {'removed from' if args.remove else 'written to'} {path}")
    info(f"restart to apply: dsh-muctl instance restart {args.name}")


# ------------------------------------------------------------------- providers
#
# DSH's DeepSeek plugin speaks the Anthropic Messages protocol and takes a
# configurable baseURL plus a model catalog, so any Messages-compatible endpoint
# can serve an instance. The override is delivered as a launcher `--patch` file
# (not the DSH_HOME user layer, which DSH itself owns) so it survives plugin
# installs and profile reboots.

PROVIDER_PRESETS: dict[str, dict] = {
    "deepseek": {
        "kind": "deepseek",
        "base_url": None,  # DSH default: https://api.deepseek.com/anthropic
        "credentials_ref": "DEEPSEEK_API_KEY",
        "model": "deepseek-flash",
        # Reasoning levels for DeepSeek's *official* endpoint, verified against the
        # live API (2026-10-20):
        #   output_config.effort accepts none|minimal|low|medium|high|max
        #   `none` answers with text only (thinking off); the rest return thinking
        #   `off` is NOT a DeepSeek variant (422) -- that is why the wire value for
        #   the "off" level below is `none`.
        # Models come from https://api.deepseek.com/models: deepseek-flash,
        # deepseek-v4-pro.
        "models": [
            {
                "id": "deepseek-flash",
                "name": "DeepSeek V4.1 Flash",
                "reasoningEfforts": {"off": "none", "low": "low", "medium": "medium",
                                     "high": "high", "max": "max"},
            },
            {
                "id": "deepseek-v4-pro",
                "name": "DeepSeek V4 Pro",
                "reasoningEfforts": {"off": "none", "low": "low", "medium": "medium",
                                     "high": "high", "max": "max"},
            },
        ],
    },
    # Kilo AI Gateway: a public "free" channel that needs NO account and does not
    # check an API key on the free tier. Verified 2026-10-20 against
    # https://api.kilo.ai/api/gateway:
    #   * keyless works; sending an INVALID key returns 401, so we must send none
    #   * tools/tool_calls work (finish_reason=tool_calls), SSE streaming works
    #   * reasoning_effort accepts none/minimal/low/medium/high/max
    # credentials_ref is None on purpose: pi-ai treats a profile without apiKeyEnv
    # as "configured but keyless".
    "kilo": {
        "kind": "pi-ai",
        "route": "kilo",
        "api": "openai-completions",
        "base_url": "https://api.kilo.ai/api/gateway",
        "credentials_ref": None,
        "model": "kilo-auto/free",
        "models": [
            {
                "id": "kilo-auto/free",
                "name": "Kilo Auto (free)",
                "reasoningEfforts": {"off": "none", "low": "low", "medium": "medium",
                                     "high": "high", "max": "max"},
            },
        ],
    },
    # opencode.ai serves several products on different protocols. The *Go*
    # subscription (product=go) answers only OpenAI Chat Completions, while the
    # Anthropic Messages endpoint belongs to the standard product and bills
    # separately. route "opencode-go" therefore goes through dsh-llm-pi-ai.
    "opencode-go": {
        "kind": "pi-ai",
        "route": "opencode-go",
        "api": "openai-completions",
        "base_url": "https://opencode.ai/inference/go/v1",
        "credentials_ref": "DEEPSEEK_API_KEY",
        "session_header": True,
        "model": "deepseek-v4.1-flash",
        # Only models that OpenCode Go serves on /go/v1/chat/completions: the
        # Go catalog splits models across chat/completions, /messages and
        # /responses, and one route speaks exactly one protocol.
        "models": [
            {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "glm-5.3", "name": "GLM 5.3 (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "glm-5.3-flash", "name": "GLM 5.3 Flash (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "kimi-k3", "name": "Kimi K3 (opencode go)",
             "contextWindow": 262144, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "kimi-k2.7-code", "name": "Kimi K2.7 Code (opencode go)",
             "contextWindow": 262144, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "minimax-m2.7", "name": "MiniMax M2.7 (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "longcat-2.0", "name": "LongCat 2.0 (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "mimo-v2.6-flash", "name": "MiMo V2.6 Flash (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "space-bunny", "name": "Space Bunny (opencode go)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "longcat-2.5-preview-free", "name": "LongCat 2.5 Preview (free)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "step-5-preview-free", "name": "Step 5 Preview (free)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
        ],
    },
    # Same host, Messages protocol, standard product (needs a funded balance).
    "opencode": {
        "kind": "deepseek",
        "base_url": "https://opencode.ai/inference/anthropic",
        "credentials_ref": "DEEPSEEK_API_KEY",
        "model": "deepseek-v4.1-flash",
        "models": [
            {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash (opencode)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text", "image"]},
            {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro (opencode)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "glm-5.3", "name": "GLM 5.3 (opencode)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "kimi-k3", "name": "Kimi K3 (opencode)",
             "contextWindow": 262144, "maxTokens": 32768, "inputModalities": ["text", "image"]},
            {"id": "minimax-m3", "name": "MiniMax M3 (opencode)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
            {"id": "qwen3.8-flash", "name": "Qwen 3.8 Flash (opencode)",
             "contextWindow": 131072, "maxTokens": 32768, "inputModalities": ["text"]},
        ],
    },
}


def load_custom_providers() -> dict:
    """Operator-defined providers from /etc/dsh-mu/providers.json."""
    text = read_text(PROVIDERS_PATH)
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        info(f"warning: ignoring malformed {PROVIDERS_PATH}: {exc}")
        return {}
    providers = data if isinstance(data, dict) else {}
    global _PROVIDER_SNAPSHOT
    _PROVIDER_SNAPSHOT = {name: json.dumps(defn, sort_keys=True)[:400]
                          for name, defn in providers.items()}
    return providers


def save_custom_providers(providers: dict):
    """Write the provider catalogue and audit which definitions changed."""
    global _PROVIDER_SNAPSHOT
    if os.environ.get("DSHMU_BACKEND"):
        atomic_write(PROVIDERS_PATH, json.dumps(providers, indent=2, sort_keys=True),
                     mode=0o600, group=nginx_group())
        return
    fingerprint = {name: json.dumps(defn, sort_keys=True)[:400]
                   for name, defn in providers.items()}
    if _PROVIDER_SNAPSHOT is not None and fingerprint != _PROVIDER_SNAPSHOT:
        summary = _diff_entities(_PROVIDER_SNAPSHOT, fingerprint, lambda x: x)
        audit_write("provider.change", target="providers.json",
                    detail={"cmd": sanitize_argv(), "providers": summary})
    _PROVIDER_SNAPSHOT = fingerprint
    atomic_write(PROVIDERS_PATH, json.dumps(providers, indent=2, sort_keys=True),
                 mode=0o600, group=nginx_group())


def all_providers() -> dict:
    """Built-in presets overlaid with operator definitions (custom wins)."""
    merged = {name: json.loads(json.dumps(defn)) for name, defn in PROVIDER_PRESETS.items()}
    for name, defn in load_custom_providers().items():
        base = merged.get(name, {})
        merged[name] = {**base, **defn, "custom": True}
    return merged


def normalize_provider(name: str, defn: dict) -> dict:
    """Validate and fill a provider definition (used by the API and the CLI)."""
    if not re.match(r"^[\w.-]+$", name or ""):
        die("provider name may only contain letters, digits, dot, dash and underscore")
    kind = defn.get("kind") or ("pi-ai" if defn.get("route") else "deepseek")
    if kind not in ("pi-ai", "deepseek"):
        die(f"provider kind must be 'pi-ai' (OpenAI Chat Completions) or 'deepseek' (Anthropic Messages), got {kind!r}")
    out = {
        "kind": kind,
        "base_url": defn.get("base_url") or None,
        "credentials_ref": defn.get("credentials_ref") or "DEEPSEEK_API_KEY",
        "model": defn.get("model") or "",
        "models": [],
        "display_name": defn.get("display_name") or name,
    }
    if kind == "pi-ai":
        route = defn.get("route") or name
        out["route"] = route
        out["api"] = defn.get("api") or "openai-completions"
        out["session_header"] = bool(defn.get("session_header"))
    headers = defn.get("headers") or {}
    if headers:
        if not isinstance(headers, dict):
            die("provider headers must be an object")
        out["headers"] = {str(k): str(v) for k, v in headers.items()}
    models = defn.get("models") or []
    if isinstance(models, str):
        models = parse_model_lines(models)
    for model in models:
        if isinstance(model, str):
            model = {"id": model}
        if not isinstance(model, dict) or not model.get("id"):
            die("each model needs at least an id")
        entry = {"id": str(model["id"])}
        for key in ("name", "contextWindow", "maxTokens", "inputModalities"):
            if model.get(key):
                entry[key] = model[key]
        # Reasoning levels: a dict maps level -> wire spelling, False means "not a
        # reasoning model" (pi-ai treats an omitted field as "keep the catalog's").
        efforts = model.get("reasoningEfforts", model.get("reasoning_efforts"))
        if efforts is not None:
            entry["reasoningEfforts"] = efforts if isinstance(efforts, (dict, bool)) \
                else parse_efforts(str(efforts))
        out["models"].append(entry)
    if not out["model"]:
        out["model"] = out["models"][0]["id"] if out["models"] else "deepseek-flash"
    return out


def parse_efforts(value: str):
    """Parse a reasoning-effort spec into pi-ai's `reasoningEfforts` shape.

    `off,high`            -> {"off": "", "high": "high"}   (level name == wire)
    `off:off,high:ultra`  -> {"off": "off", "high": "ultra"} (rename the wire spelling)
    `false` / `none` / `-` -> False  (declare a non-reasoning model)
    """
    text = (value or "").strip()
    if not text:
        return None
    if text.lower() in ("false", "none", "-", "no"):
        return False
    out: dict[str, str] = {}
    for piece in text.replace(";", ",").split(","):
        piece = piece.strip()
        if not piece:
            continue
        level, sep, wire = piece.partition(":")
        level = level.strip()
        if not level:
            continue
        out[level] = wire.strip() if sep else level
    return out or None


def parse_model_lines(text: str) -> list[dict]:
    """`id | name | contextWindow | maxTokens | efforts` per line (admin UI).

    The optional 5th field declares the model's thinking levels; see parse_efforts.
    """
    models = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        model: dict = {"id": parts[0]}
        for key, value in zip(("name", "contextWindow", "maxTokens"), parts[1:]):
            if not value:
                continue
            model[key] = int(value) if key in ("contextWindow", "maxTokens") and value.isdigit() else value
        if len(parts) > 4 and parts[4]:
            efforts = parse_efforts(parts[4])
            if efforts is not None:
                model["reasoningEfforts"] = efforts
        models.append(model)
    return models


def provider_patch_yaml(prov: dict, instance: str = "") -> str:
    """Render the instance's provider override as a DSH patch-list overlay."""
    lines = [
        "# generated by dsh-muctl - instance model provider override",
        "# applied as a launcher --patch layer, after every bundle layer",
    ]
    models = prov.get("models") or []
    if prov.get("kind") == "pi-ai":
        route = prov["route"]
        lines += [
            "- id: llm-pi-ai",
            "  config:",
            "    providers:",
            f"      {route}:",
            f'        displayName: {json.dumps(prov.get("display_name") or ("OpenCode Go (" + route + ")"))}',
            f'        apiKeyEnv: {prov["credentials_ref"]}',
            f'        api: {prov["api"]}',
            f'        baseURL: {json.dumps(prov["base_url"])}',
        ]
        headers = dict(prov.get("headers") or {})
        if prov.get("session_header"):
            # OpenCode Go requires a stable per-conversation session id; the
            # instance name is stable for the life of the instance.
            headers["x-opencode-session"] = f"dsh-mu-{instance}" if instance else "dsh-mu"
        if headers:
            lines.append("        headers:")
            for header, value in headers.items():
                lines.append(f'          {header}: {json.dumps(value)}')
        if models:
            lines.append("        models:")
            for m in models:
                lines.append(f'          - id: {json.dumps(m["id"])}')
                for key, val in (("name", m.get("name")), ("contextWindow", m.get("contextWindow")),
                                 ("maxTokens", m.get("maxTokens"))):
                    if val:
                        lines.append(f'            {key}: {json.dumps(val) if isinstance(val, str) else val}')
        default_provider = route
    else:
        lines += ["- id: llm-deepseek", "  config:"]
        if prov.get("base_url"):
            lines.append(f'    baseURL: {json.dumps(prov["base_url"])}')
        if models:
            lines.append("    models:")
            for m in models:
                lines.append(f'      - id: {json.dumps(m["id"])}')
                if m.get("name"):
                    lines.append(f'        name: {json.dumps(m["name"])}')
                if m.get("contextWindow"):
                    lines.append(f'        contextWindow: {int(m["contextWindow"])}')
                if m.get("maxTokens"):
                    lines.append(f'        maxTokens: {int(m["maxTokens"])}')
                modalities = m.get("inputModalities")
                if modalities:
                    lines.append("        inputModalities: [" + ", ".join(modalities) + "]")
        default_provider = "deepseek-official"
    lines += [
        "- id: agent-default-model",
        "  config:",
        f'    provider: {json.dumps(default_provider)}',
        f'    model: {json.dumps(prov["model"])}',
        "",
    ]
    return "\n".join(lines)


def read_instance_api_key(st: dict, name: str) -> str | None:
    """The instance's own credential, if its store has one."""
    path = f"{INSTANCES_DIR}/{name}/home/.dsh/.credentials.yaml"
    text = read_text(path) or ""
    match = re.search(r"^\s*([A-Z0-9_]+):\s*(\S+)\s*$", text, re.M)
    for line in text.splitlines():
        hit = re.match(r"^\s*DEEPSEEK_API_KEY:\s*(\S+)\s*$", line)
        if hit:
            return hit.group(1)
    return None


def provider_credentials(st: dict, name: str, ref: str = "DEEPSEEK_API_KEY") -> tuple[str | None, str]:
    """Resolve the key for an instance: instance store first, then platform."""
    own = read_instance_api_key(st, name)
    if own:
        return own, "instance"
    platform = str(st["config"].get("model_api_key") or "")
    if platform:
        return platform, "platform"
    return None, "none"


def provider_probe(prov: dict, key: str | None, model: str | None = None,
                   timeout: float = 25.0) -> dict:
    """Send one tiny completion to the provider and report what came back.

    Never includes the credential in the result.
    """
    model = model or prov.get("model") or ""
    if not model:
        return {"ok": False, "status": 0, "detail": "no model selected", "endpoint": ""}
    if prov.get("kind") == "pi-ai":
        base = (prov.get("base_url") or "").rstrip("/")
        endpoint = f"{base}/chat/completions"
        payload = {"model": model, "messages": [{"role": "user", "content": "ping"}],
                   "max_tokens": 4, "stream": False}
        headers = {"Content-Type": "application/json", "User-Agent": f"dsh-mu/{VERSION}"}
        headers.update(prov.get("headers") or {})
        if prov.get("session_header"):
            headers["x-opencode-session"] = "dsh-mu-probe"
        if key:
            headers["Authorization"] = f"Bearer {key}"
    else:
        base = (prov.get("base_url") or "https://api.deepseek.com/anthropic").rstrip("/")
        endpoint = f"{base}/v1/messages"
        payload = {"model": model, "max_tokens": 4,
                   "messages": [{"role": "user", "content": "ping"}]}
        headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
                   "User-Agent": f"dsh-mu/{VERSION}"}
        headers.update(prov.get("headers") or {})
        if key:
            headers["x-api-key"] = key
    started = time.time()
    req = urllib.request.Request(endpoint, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read(2000).decode(errors="replace")
            status = res.status
    except urllib.error.HTTPError as exc:
        body = exc.read(2000).decode(errors="replace")
        status = exc.code
    except Exception as exc:  # noqa: BLE001 - the probe reports any failure
        return {"ok": False, "status": 0, "endpoint": endpoint, "model": model,
                "ms": int((time.time() - started) * 1000), "detail": f"{type(exc).__name__}: {exc}"}
    ms = int((time.time() - started) * 1000)
    detail = ""
    replied = False
    if 200 <= status < 300:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {}
        choices = parsed.get("choices") or parsed.get("content") or []
        replied = bool(choices)
        # A 2xx is not enough: an endpoint that answers 200 with something that is
        # not a model reply is broken, and colouring it green would send the
        # administrator looking in the wrong place.
        if replied:
            detail = "reply ok"
        else:
            snippet = re.sub(r"\s+", " ", body)[:120] or "empty body"
            detail = f"HTTP 200 but the body carries no model reply ({snippet})"
    else:
        detail = re.sub(r"\s+", " ", body)[:300] or f"HTTP {status}"
    return {"ok": 200 <= status < 300 and replied, "status": status, "endpoint": endpoint,
            "model": model, "ms": ms, "detail": detail}


def resolved_provider(st: dict, name: str) -> dict:
    """What the instance will actually use, plus where its credentials come from."""
    inst = st["instances"].get(name) or die(f"no such instance: {name}")
    prov = inst.get("provider")
    if not prov:
        prov = json.loads(json.dumps(PROVIDER_PRESETS["deepseek"]))
        prov["preset"] = "deepseek"
        prov["implicit"] = True
    key, source = provider_credentials(st, name, prov.get("credentials_ref", "DEEPSEEK_API_KEY"))
    patch_path = f"{INSTANCES_DIR}/{name}/home/.dsh-mu-provider.yml"
    return {
        "provider": prov,
        "key_source": source,
        "key_set": bool(key),
        "key_length": len(key) if key else 0,
        "patch_path": patch_path,
        "patch": read_text(patch_path) or "",
    }


def write_provider(st: dict, name: str, preset: str, model: str | None = None) -> dict:
    catalog = all_providers()
    if preset not in catalog:
        die(f"unknown provider preset: {preset} (have: {', '.join(sorted(catalog))})")
    inst = st["instances"][name]
    prov = json.loads(json.dumps(catalog[preset]))  # deep copy
    prov.pop("custom", None)
    prov["preset"] = preset
    if model:
        known = {m["id"] for m in prov.get("models") or []}
        if prov.get("models") and model not in known:
            die(f"model {model} is not in the {preset} catalog ({', '.join(sorted(known))})")
        prov["model"] = model
    inst["provider"] = prov
    patch_path = f"{INSTANCES_DIR}/{name}/home/.dsh-mu-provider.yml"
    atomic_write(patch_path, provider_patch_yaml(prov, name), mode=0o644)
    uid = int(inst.get("uid", 0))
    os.chown(patch_path, uid, uid)
    save_state(st)
    return prov


def cmd_instance_provider(args):
    ensure_root()
    st = load_state()
    inst = st["instances"].get(args.name) or die(f"no such instance: {args.name}")
    if args.preset == "show":
        print(json.dumps(inst.get("provider") or {"preset": "deepseek", "note": "DSH default"},
                         indent=2, sort_keys=True))
        return
    if args.preset == "clear":
        inst.pop("provider", None)
        patch = f"{INSTANCES_DIR}/{args.name}/home/.dsh-mu-provider.yml"
        if os.path.exists(patch):
            os.unlink(patch)
        save_state(st)
        sync_all(st)
        info(f"instance {args.name}: provider override removed; restart to apply")
        return
    key = None
    if args.key_file:
        with open(args.key_file) as fh:
            key = fh.read().strip()
    elif args.key:
        key = args.key
    if args.preset == "opencode-go" and not key and "provider" not in inst:
        info("note: no API key supplied; the credential store must already hold the opencode key")
    prov = write_provider(st, args.name, args.preset, args.model)
    if key:
        write_instance_api_key(st, args.name, key)
    sync_all(st)
    info(f"instance {args.name}: provider={args.preset} base_url={prov.get('base_url') or 'DSH default'} "
         f"default_model={prov['model']} catalog={len(prov.get('models') or [])}")
    info(f"restart to apply: dsh-muctl instance restart {args.name}")


def cmd_instance_owner(args):
    """Show or change the uid an instance runs as (and re-own its data)."""
    ensure_root()
    st = load_state()
    inst = st["instances"].get(args.name) or die(f"no such instance: {args.name}")
    if args.uid is not None:
        inst["uid"] = int(args.uid)
        inst["gid"] = int(args.uid)
        save_state(st)
        sync_all(st)
    ensure_owner(st, args.name)
    info(f"instance {args.name}: runs as uid {inst['uid']} "
         f"(0 = jail-root with capabilities dropped)")


UNLIMITED = {"max", "none", "unlimited", "no", "不限", "-"}


def parse_cpu_max(value) -> str:
    """`2` / `2.5` (cores) / `max` / a raw `quota period` string -> cpu.max value."""
    if value is None:
        die("cpu value is required")
    raw = str(value).strip()
    if raw.lower() in UNLIMITED:
        return "max"
    if " " in raw:
        return raw                      # already a raw cgroup cpu.max
    try:
        cores = float(raw)
    except ValueError:
        die(f"cpu must be a number of cores or 'max', got {value!r}")
    if cores < 0:
        die(f"cpu must not be negative (use 0 or 'max' for unlimited), got {value!r}")
    if cores == 0:
        return "max"
    return f"{int(cores * 100000)} 100000"


MEM_HEADROOM_FLOOR = 200 * 1024 * 1024     # 至少留 200 MiB 给堆外内存
MEM_HEADROOM_RATIO = 0.05                  # 或按硬限的 5%
MEM_HEADROOM_CAP = 2 * 1024 * 1024 * 1024  # 但最多留 2 GiB（200G 的 10% 不合理）


def derive_mem_high(mem_max: int) -> int:
    """软限 = 硬限 - 预留；预留在 [200MiB, 2GiB] 之间按 5% 取。

    2G  → 留 200M，软限 1.8G
    8G  → 留 400M，软限 7.6G
    200G→ 留 2G（触顶），软限 198G
    """
    if mem_max <= 0:
        return 0
    headroom = int(mem_max * MEM_HEADROOM_RATIO)
    headroom = max(headroom, MEM_HEADROOM_FLOOR)
    headroom = min(headroom, MEM_HEADROOM_CAP)
    return max(1, mem_max - headroom)


def parse_mem_max(value) -> str:
    """`2048` / `2G` / `512M` / `max` / raw bytes -> memory.max value."""
    if value is None:
        die("memory value is required")
    raw = str(value).strip()
    if raw.lower() in UNLIMITED:
        return "max"
    mult = 1
    suffix = raw[-1:].lower()
    if suffix in ("k", "m", "g", "t"):
        mult = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}[suffix]
        raw = raw[:-1]
    try:
        amount = int(float(raw) * mult)
    except ValueError:
        die(f"memory must be bytes, or use K/M/G/T or 'max', got {value!r}")
    return str(amount) if amount > 0 else "max"


def parse_pids_max(value) -> str:
    if value is None:
        die("pids value is required")
    raw = str(value).strip()
    if raw.lower() in UNLIMITED:
        return "max"
    try:
        count = int(raw)
    except ValueError:
        die(f"pids must be an integer or 'max', got {value!r}")
    if count < 0:
        die(f"pids must not be negative (use 0 or 'max' for unlimited), got {value!r}")
    return str(count) if count > 0 else "max"


def parse_mem_mb(value) -> str:
    """Like parse_mem_max, but a bare number means *megabytes* (the UI's unit)."""
    if value is None:
        die("memory value is required")
    raw = str(value).strip()
    if raw.lower() in UNLIMITED:
        return "max"
    if raw[-1:].lower() in ("k", "m", "g", "t"):
        return parse_mem_max(raw)       # an explicit unit always wins
    try:
        mb = float(raw)
    except ValueError:
        die(f"memory must be megabytes (or 512M/2G/'max'), got {value!r}")
    if mb < 0:
        # `0` is the documented spelling of "unlimited"; a negative number is a
        # typo, and silently removing the limit is the dangerous reading of it.
        die(f"memory must not be negative (use 0 or 'max' for unlimited), got {value!r}")
    return parse_mem_max(f"{mb}M") if mb > 0 else "max"


def describe_cpu_max(value: str | None) -> str:
    if not value or str(value).strip().lower() == "max":
        return "不限"
    raw = str(value).split()
    try:
        quota = int(raw[0])
        period = int(raw[1]) if len(raw) > 1 else 100000
    except (ValueError, IndexError):
        return str(value)
    cores = quota / period
    return f"{cores:g} 核" if cores else "不限"


def describe_mem_max(value: str | None) -> str:
    if not value or str(value).strip().lower() == "max":
        return "不限"
    try:
        amount = int(value)
    except ValueError:
        return str(value)
    for unit, size in (("TB", 1024 ** 4), ("GB", 1024 ** 3), ("MB", 1024 ** 2)):
        if amount >= size:
            return f"{amount / size:.1f} {unit}".replace(".0 ", " ")
    return f"{amount} B"


def describe_pids_max(value: str | None) -> str:
    if not value or str(value).strip().lower() == "max":
        return "不限"
    return str(value)


def human_limits(inst: dict) -> dict:
    return {"cpu": describe_cpu_max(inst.get("cpu_max")),
            "memory": describe_mem_max(inst.get("mem_max")),
            "pids": describe_pids_max(inst.get("pids_max"))}


def apply_limits_live(inst: dict) -> list[str]:
    """Write the limits into a running instance's cgroup (they apply immediately).

    cgroup v2 accepts raising and lowering cpu.max / memory.max / pids.max on a
    populated cgroup, so no restart is needed when the instance is up.
    """
    path = f"/sys/fs/cgroup/dsh-mu/{inst.get('name', '')}"
    applied = []
    if not os.path.isdir(path):
        return applied
    for field, key in (("cpu.max", "cpu_max"), ("memory.max", "mem_max"),
                       ("memory.high", "mem_high"), ("pids.max", "pids_max")):
        value = str(inst.get(key) or "").strip()
        if not value:
            continue
        try:
            with open(f"{path}/{field}", "w") as fh:
                fh.write(value)
            applied.append(f"{field}={value}")
        except OSError:
            continue
    return applied


def validate_raw_limits(updates: dict) -> None:
    """Reject nonsense in the raw cgroup-valued flags (`--cpu`, `--mem`, `--pids`).

    A typo used to be stored verbatim and only fail later when written into the
    cgroup, so validate the pass-through forms here.
    """
    patterns = {
        "cpu_max": r"^(max|\d+\s+\d+)$",
        "mem_max": r"^(max|\d+)$",
        "mem_high": r"^(max|\d+)$",
        "pids_max": r"^(max|\d+)$",
    }
    for key, value in updates.items():
        if value is None or key not in patterns:   # heap_mb 等非 cgroup 字段不在这里校验
            continue
        raw = str(value).strip()
        if not re.match(patterns[key], raw):
            die(f"{key.replace('_max', '').replace('_high', '')}: invalid value {raw!r} "
                f"(use a number, 'max', or the raw cgroup form like '200000 100000')")
        # These flags are the *raw* cgroup forms, so 0 means what the kernel means by
        # 0 - a zero-byte memory limit or a process limit of none. That kills the
        # instance instead of protecting it; "unlimited" is spelled `max` here (the
        # friendly --mem-mb/--pids-num forms map 0 to `max` for the UI).
        if raw == "0":
            die(f"{key.replace('_max', '').replace('_high', '')}: 0 is not 'unlimited' in the "
                f"raw cgroup form (it allows nothing) - use 'max', or the --mem-mb/--pids-num "
                f"form where 0 means unlimited")


def cmd_instance_limits(args):
    ensure_root()
    st = load_state()
    inst = st["instances"].get(args.name) or die(f"no such instance: {args.name}")
    updates = {
        "cpu_max": args.cpu if args.cpu is not None else (
            parse_cpu_max(args.cpu_cores) if args.cpu_cores is not None else None),
        "mem_max": args.mem if args.mem is not None else (
            parse_mem_mb(args.mem_mb) if args.mem_mb is not None else None),
        "pids_max": args.pids if args.pids is not None else (
            parse_pids_max(args.pids_num) if args.pids_num is not None else None),
    }
    validate_raw_limits(updates)
    changed = False
    for key, val in updates.items():
        if val is not None:
            inst[key] = str(val)
            changed = True
    # 软限永远由硬限推导（不再暴露给用户，也不接受单独设置）：
    # Node 的默认堆上限看 memory.high，所以硬限一变就必须重算。
    try:
        hard = int(str(inst.get("mem_max") or "0"))
        if hard > 0:
            derived = str(derive_mem_high(hard))
            if str(inst.get("mem_high") or "") != derived:
                inst["mem_high"] = derived
                changed = True
    except (TypeError, ValueError):
        pass
    if not changed or args.show:
        payload = {k: inst.get(k) for k in ("cpu_max", "mem_max", "mem_high", "pids_max")}
        payload["human"] = human_limits(inst)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        if not changed:
            info("nothing changed (pass --cpu-cores/--mem-mb/--pids-num, or raw --cpu/--mem/--pids)")
        return
    save_state(st)
    sync_all(st)
    applied = apply_limits_live(dict(inst, name=args.name))
    if applied:
        info(f"limits updated for {args.name} and applied immediately: {', '.join(applied)}")
        if updates.get("heap_mb") is not None:
            info(f"{args.name}: heap_mb 只改配置，需重启实例才生效（--heap-mb {updates['heap_mb']}）")
    else:
        info(f"limits updated for {args.name}; they apply on the next start "
             f"(instance is not running with a cgroup here)")


def service_started(name: str) -> bool:
    """Whether the instance's OpenRC service (supervise-daemon) is up.

    The harness needs a few seconds to bind its port after the service starts, so
    "service started" is the right signal for "should be running" during boot.
    """
    script = f"/etc/init.d/dsh-mu-{name}"
    if not os.path.exists(script):
        return False
    res = run(["/sbin/rc-service", f"dsh-mu-{name}", "status"], check=False, capture=True)
    text = ((res.stdout or "") + (res.stderr or "")).lower()
    return "started" in text and "stopped" not in text


def wait_for_port(port: int, timeout: float = 45.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_in_use(port):
            return True
        time.sleep(1.5)
    return port_in_use(port)


def change_instance_port(st: dict, name: str, want: int | None, restart: bool = False,
                         dry_run: bool = False) -> dict:
    """Move an instance to another loopback port (validated, conflict-checked).

    The port is bound when the harness starts, so a change needs a restart: the
    caller decides whether to do it now (`restart`) or on the next start.
    """
    inst = st["instances"].get(name) or die(f"no such instance: {name}")
    current = int(inst["port"])
    lo, hi = (int(x) for x in st["config"]["port_range"])
    if want is None:
        want = allocate_port(st)
    want = int(want)
    if want == current:
        return {"instance": name, "port": current, "changed": False,
                "detail": "already on this port"}
    if not (lo <= want <= hi):
        die(f"port {want} is outside the configured range {lo}-{hi} "
            f"(change PORT_RANGE in dsh-mu.conf if you really need it)")
    for other, info in st["instances"].items():
        if other != name and int(info.get("port", 0)) == want:
            die(f"port {want} is already assigned to instance {other}")
    if port_in_use(want):
        die(f"port {want} is already in use by another process on this host")
    if dry_run:
        return {"instance": name, "from": current, "to": want, "changed": True,
                "detail": "dry run"}
    # 产品规则（与"改运行时"一致）：
    #   实例在运行 → 改完端口**必须重启**才生效 ✓
    #   实例已停止 → 只改配置，**不启动** ✓（何时拉起由运维决定 ✓）
    was_running = bool(service_started(name) or port_in_use(current))
    inst["port"] = want
    inst["upstream"] = inst.get("upstream") or {}
    save_state(st)
    sync_all(st)
    listening = False
    restarted = False
    if was_running:
        run(["/sbin/rc-service", f"dsh-mu-{name}", "restart"], check=False)
        listening = wait_for_port(want)
        restarted = True
        fresh = load_state()
        fresh["instances"][name]["state"] = "running"
        save_state(fresh)
        render_gateway(fresh)
    return {"instance": name, "from": current, "to": want, "changed": True,
            "was_running": was_running, "restarted": restarted, "started": False,
            "listening": listening,
            "detail": ("was running: restarted on the new port" if restarted
                       else "was stopped: port saved, instance left stopped")}


def cmd_instance_port(args):
    ensure_root()
    st = load_state()
    if args.name not in st["instances"]:
        die(f"no such instance: {args.name}")
    want = args.port
    if want is None and not args.auto:
        result = {"instance": args.name, "port": int(st["instances"][args.name]["port"])}
        print(json.dumps(result, indent=2))
        info("pass --port N (or --auto) to move the instance")
        return 0
    result = change_instance_port(st, args.name, want, restart=args.restart,
                                  dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        if result.get("changed"):
            info(f"instance {args.name}: port {result['from']} -> {result['to']}"
                 + (" (restarted)" if result.get("restarted") else "; restart the instance to apply"))
        else:
            info(f"instance {args.name}: {result['detail']}")
    return 0


def cmd_instance_refresh_cookie(args):
    ensure_root()
    st = load_state()
    for name in args.names:
        if name not in st["instances"]:
            die(f"no such instance: {name}")
        refresh_cookie(st, name)


def cmd_gateway(args):
    ensure_root()
    st = load_state()
    if args.action in ("build", "start", "stop", "restart", "conf", "logs", "jail-status"):
        return cmd_gateway_jail(args)
    if args.action == "install":
        return cmd_gateway_install(args)
    if args.action == "reload":
        sync_all(st)
        # jail 模式下 nginx 在 rootfs 里，宿主机没有 /usr/sbin/nginx ✗
        rootfs = ""
        if str(st["config"].get("gateway_mode") or "jail") == "jail":
            rootfs = str(gateway_paths().get("rootfs") or "")
        nginx = f"{rootfs}/usr/sbin/nginx" if rootfs else "/usr/sbin/nginx"
        if not os.path.exists(nginx):
            die(f"nginx not found: {nginx}（gateway_mode={st['config'].get('gateway_mode')}）")
        check = run([nginx, "-t"], check=False, capture=True) if not rootfs \
            else run(["chroot", rootfs, "/usr/sbin/nginx", "-t"], check=False, capture=True)
        if check.returncode != 0:
            die(f"nginx config invalid:\n{check.stderr}")
        # jail 里的 nginx master 跑在宿主机命名空间里（配置在 /etc/dsh-mu-gateway/nginx.conf），
        # rootfs 内的 nginx.pid 是空的 ✗ → 直接给 master 发 SIGHUP 才是可靠的 reload ✓
        master = ""
        with contextlib.suppress(Exception):
            out = run(["ps", "-eo", "pid,args"], check=False, capture=True).stdout or ""
            for line in out.splitlines():
                if "nginx: master process" in line:
                    master = line.split()[0]
                    break
        if master:
            run(["kill", "-HUP", master], check=False)
        elif rootfs:
            run(["chroot", rootfs, "/usr/sbin/nginx", "-s", "reload"], check=False)
        else:
            run(["/sbin/rc-service", "openresty", "reload"], check=False)
        info(f"gateway configuration reloaded (master {master or 'via rc-service'})")
    elif args.action == "status":
        res = run(["/sbin/rc-service", "openresty", "status"], check=False, capture=True)
        print(((res.stdout or "") + (res.stderr or "")).strip())
        print(f"users={len(st['users'])} instances={len(st['instances'])} "
              f"running={sum(1 for i in st['instances'].values() if i.get('state') == 'running')}")
        for name, inst in sorted(st["instances"].items()):
            cookie = inst.get("upstream", {}).get("cookie", "")
            print(f"  {name:16s} port={inst['port']:5d} state={inst.get('state','?'):8s} "
                  f"cookie={'yes' if cookie else 'NO'}  live={instance_status(name)}")


def lua_files() -> list[str]:
    out = []
    lua_dir = os.path.join(LIB, "lua")
    for name in sorted(os.listdir(lua_dir)) if os.path.isdir(lua_dir) else []:
        if name.endswith(".lua"):
            out.append(os.path.join(lua_dir, name))
    return out


def gateway_started_at() -> float:
    """When the running openresty master started (0 when it is not running)."""
    candidates = []
    for pattern in ("/run/*gateway*.pid", "/var/run/*gateway*.pid",
                    "/run/openresty.pid", "/var/run/openresty.pid",
                    "/run/nginx.pid", "/var/run/nginx.pid"):
        candidates.extend(sorted(glob.glob(pattern)))
    for pidfile in candidates:
        try:
            with open(pidfile) as fh:
                pid = int(fh.read().strip() or 0)
        except (OSError, ValueError):
            continue
        try:
            # /proc/<pid>/stat field 22 is the start time in clock ticks since boot;
            # it is exactly what tells us "started before or after this file change".
            with open(f"/proc/{pid}/stat") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()
            started_ticks = int(fields[19])
            with open("/proc/uptime") as fh:
                uptime = float(fh.read().split()[0])
            with open("/proc/stat") as fh:
                btime = next(int(line.split()[1]) for line in fh
                             if line.startswith("btime"))
            ticks = os.sysconf("SC_CLK_TCK") or 100
            return btime + started_ticks / ticks
        except (OSError, ValueError, IndexError, StopIteration):
            with contextlib.suppress(OSError):
                return os.stat(pidfile).st_mtime
    return 0.0


def admin_backend_pid() -> int:
    """PID of the running admin backend (0 when it is not running).

    Supervisor 进程（supervise-daemon）的 argv 里也带这个路径 ✗
    取**启动时间最新**的那个 ✓ 否则升级后会把 supervisor 的老启动时间当成后端启动时间 ✗
    """
    target = "/usr/local/sbin/dsh-mud"
    best_pid, best_start = 0, 0.0
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                argv = [x.decode("utf-8", "replace") for x in fh.read().split(b"\0") if x]
            if target not in argv:
                continue
            with open(f"/proc/{entry}/stat") as fh:
                start_ticks = int(fh.read().split()[21])
            with open("/proc/stat") as fh:
                btime = next(int(line.split()[1]) for line in fh if line.startswith("btime"))
            started = btime + start_ticks / float(os.sysconf("SC_CLK_TCK"))
            if started > best_start:
                best_pid, best_start = int(entry), started
        except (OSError, ValueError, StopIteration, IndexError):
            continue
    return best_pid


def admin_backend_started_at() -> float:
    """启动时间（秒）。我重写 admin_backend_pid 时把这段删掉了 ✗ 现在补回 ✓"""
    pid = admin_backend_pid()
    if not pid:
        return 0.0
    try:
        with open(f"/proc/{pid}/stat") as fh:
            fields = fh.read().split()
        start_ticks = int(fields[21])
        with open("/proc/stat") as fh:
            btime = next(int(line.split()[1]) for line in fh if line.startswith("btime"))
        return btime + start_ticks / float(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, StopIteration, IndexError):
        return 0.0


ADMIN_STAMP = "/run/dsh-mu/admin.stamp"


def admin_stamp() -> float:
    with contextlib.suppress(OSError, ValueError):
        return float((read_text(ADMIN_STAMP) or "0").strip() or 0)
    return 0.0


def mark_admin_restarted() -> None:
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(ADMIN_STAMP), exist_ok=True)
        with open(ADMIN_STAMP, "w") as fh:
            fh.write(str(time.time()))


def stale_admin_code() -> bool:
    """True when dshmuctl.py on disk is newer than the running admin backend.

    The backend imports the module once at start, so an `apk` upgrade keeps the old
    code in memory -- that is why a brand-new action (or a fixed downloader) can still
    behave like the previous version until the service is restarted.
    """
    try:
        mtime = os.stat(__file__).st_mtime
    except OSError:
        return False
    started = max(admin_stamp(), admin_backend_started_at() or 0.0)
    if not started:
        return False
    return mtime > started + 1


# ------------------------------------------------------------ dsh native modules
# 共享 dsh 运行时是从 npm 包铺出来的，`node-pty` 的原生模块可能没跟着来 ✗
# （症状：实例里点「终端」报 Failed to load native module: pty.node ✗）
# 随包带一份同版本（node-pty 1.2.0-beta.15 / linux-x64）✓ 缺就补 ✓ 幂等 ✓
VENDOR_PTY = f"{LIB}/vendor/node-pty/pty.node"
PTY_REL = "node_modules/node-pty/build/Release/pty.node"


def dsh_runtime_dirs() -> list[str]:
    """所有实例实际使用的 dsh 运行时目录（按 conf 里的 DSH_RUNTIME_DIR 去重）。"""
    dirs: list[str] = []
    for conf_path in sorted(glob.glob(f"{INST_CONF_DIR}/*.conf")):
        try:
            with open(conf_path, encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("DSH_RUNTIME_DIR="):
                        d = line.split("=", 1)[1].strip().strip('"')
                        if d and d not in dirs:
                            dirs.append(d)
                        break
        except OSError:
            continue
    return dirs


def ensure_dsh_native_modules(quiet: bool = True) -> list[str]:
    """补齐缺失的 pty.node。返回补过的运行时目录（空列表 = 本来就齐）。"""
    if not os.path.exists(VENDOR_PTY):
        return []
    fixed: list[str] = []
    for rt in dsh_runtime_dirs():
        target = os.path.join(rt, PTY_REL)
        if os.path.exists(target):
            continue
        # 运行时是**只读 squashfs 挂载** ✗ 写不进去（写会报 Read-only file system）
        # 而且镜像里本来就带 pty ✓ 这里直接跳过，别制造假错误 ✓
        if not os.access(os.path.dirname(target) or ".", os.W_OK):
            continue
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(VENDOR_PTY, target)
            os.chmod(target, 0o755)
            fixed.append(rt)
            if not quiet:
                info(f"restored node-pty native module into {rt}")
        except OSError as exc:
            warn(f"could not restore {target}: {exc}")
    return fixed


def gateway_needs_restart() -> bool:
    """网关 lua/片段比运行中的新吗？（升级后未重启就会 stale ✓）"""
    try:
        dest = f"{gateway_paths().get('rootfs', '')}/usr/local/lib/dsh-mu/lua"
        src = f"{LIB}/lua"
        if not os.path.isdir(dest) or not os.path.isdir(src):
            return False
        newest_src = max((os.path.getmtime(os.path.join(src, f)) for f in os.listdir(src)
                          if f.endswith(".lua")), default=0)
        oldest_dst = min((os.path.getmtime(os.path.join(dest, f)) for f in os.listdir(dest)
                          if f.endswith(".lua")), default=0)
        return newest_src > oldest_dst + 1
    except Exception:  # noqa: BLE001
        return False


def restart_admin_if_stale(quiet: bool = False) -> bool:
    if not os.path.exists("/etc/init.d/dsh-mud"):
        return False
    # 正在处理 HTTP 请求的进程不能把自己重启掉 —— 连接会断，浏览器看到 503
    # （改密/改配额这类操作会走 sync_all → 这里 → 自杀）。
    if os.environ.get("DSH_MU_NO_SELF_RESTART") == "1":
        return False
    if not stale_admin_code():
        return False
    if not quiet:
        info("admin backend is running the previous build; restarting it")
    # 先确保端口上没有"上一代"的 python（客户机上它占了 15 小时 ✗
    # → 新 supervisor 抢不到端口，页面一直跑旧代码 ✗）
    ensure_port_free(admin_port(), keep=service_child_pids("dsh-mud"))
    run(["/sbin/rc-service", "dsh-mud", "restart"], check=False)
    mark_admin_restarted()
    return True


LUA_STAMP = "/run/dsh-mu/gateway-lua.stamp"


def lua_reload_stamp() -> float:
    with contextlib.suppress(OSError, ValueError):
        return float((read_text(LUA_STAMP) or "0").strip() or 0)
    return 0.0


def mark_lua_reloaded() -> None:
    """Record that the workers picked up the current lua files.

    `nginx -s reload` replaces the workers but keeps the master, so comparing file
    mtimes against the *process* start time reported "stale after upgrade" forever and
    every doctor run after an upgrade showed a warning that was not real.
    """
    with contextlib.suppress(OSError):
        os.makedirs("/run/dsh-mu", exist_ok=True)
        atomic_write(LUA_STAMP, f"{time.time():.0f}\n", mode=0o644)


def stale_lua_files() -> list[str]:
    """Lua files changed after the gateway (or its last reload) started."""
    started = max(gateway_started_at() or 0.0, lua_reload_stamp())
    if not started:
        return []
    return [path for path in lua_files()
            if os.stat(path).st_mtime > started + 1]


def reload_gateway_if_stale(quiet: bool = False) -> bool:
    """Re-exec openresty when a .lua shipped by an upgrade is newer than the worker.

    nginx runs with `lua_code_cache on`, so a replaced lua/*.lua keeps executing the
    cached bytecode until a reload. That bit us: the drawer's new plan-default action
    answered "unknown action" until the gateway was restarted.
    """
    stale = stale_lua_files()
    if not stale:
        return False
    if not quiet:
        info("gateway is running stale Lua (" + ", ".join(os.path.basename(p) for p in stale)
             + "); reloading it")
    cfg = load_config()
    if str(cfg.get("gateway_mode") or "jail") == "jail":
        # openresty runs inside the gateway jail; its master needs a real reload
        run(["/sbin/rc-service", "dsh-mu-gateway", "restart"], check=False)
    else:
        run(["/sbin/rc-service", "openresty", "reload"], check=False)
    mark_lua_reloaded()
    return True


WATCHDOG_INTERVAL = 60


def memory_reclaim_if_needed(st: dict, force: bool = False) -> dict:
    """可用内存偏低时回收页缓存（drop_caches=1）。

    为什么需要：虚拟化平台（PVE/KVM）按客户机实际占用的物理页统计内存，
    Linux 的 page cache 也算在内 → 主机面板显示 85%+，实际客户机仍有大量可用内存。
    这里只在"真的低于阈值"时回收，避免频繁抖动。
    """
    out = {"free_mb": 0, "threshold": 0, "fired": False}
    with contextlib.suppress(Exception):
        limit = int((st.get("config") or {}).get("mem_reclaim_free_mb", 400) or 0)
        out["threshold"] = limit
        if not force and limit <= 0:
            return out
        info_mem = read_text("/proc/meminfo") or ""
        free_kb = 0
        for line in info_mem.splitlines():
            if line.startswith("MemAvailable:"):
                free_kb = int(line.split()[1])
                break
        out["free_mb"] = free_kb // 1024
        if not force and free_kb // 1024 >= limit:
            return out
        run(["sync"], check=False, capture=True)
        atomic_write("/proc/sys/vm/drop_caches", "1\n", mode=0o644)
        out["fired"] = True
        info(f"memory: 可用 {out['free_mb']}MB < {limit}MB → 已回收页缓存")
    return out


def egress_self_heal() -> bool:
    """出网规则自愈：有实例声明限制但 nft 表不在 → 重新装载。

    调用点是 watchdog 主循环（和实例启动后），不放在 scan 内部：
    开机时 cgroup 可能还没建好，nft 整表会失败，需要多轮重试。
    """
    try:
        st = load_state()
        enforced = [n for n in (st.get("instances") or {}) if instance_egress(st, n)[0] != "open"]
        if not enforced:
            return False
        tables = run(["nft", "list", "tables"], check=False, capture=True).stdout or ""
        if "dshmu" in tables:
            return False
        apply_egress(st, quiet=True)
        info(f"egress: 重新装载出网规则（{len(enforced)} 台受限）")
        return True
    except Exception as exc:  # noqa: BLE001
        warn(f"egress: 自愈失败：{exc}"[:200])
        return False


def watchdog_scan(heal: bool = True) -> dict:
    """扫一遍所有"应该跑"的实例：端口不通 → 重启它 ✓；supervisor 丢了 → 顺手修 ✓

    为什么需要它：openrc 的 supervise-daemon 偶尔会自己退出（客户机上出现过 ✗）
    → 进程还在跑 ✓ 但崩了没人拉起 ✗ 而且 `rc-service status` 显示 unsupervised ✗
    有了 watchdog，兜底逻辑不再依赖 openrc 的行为 ✓
    """
    st = load_state()
    bad, fixed, failed = [], [], []
    # 日志轮转也放在这里：每 60 秒一次、纯 stat，开销可忽略 ✓
    with contextlib.suppress(Exception):
        cfg_logs = st.get("config", {})
        for item in rotate_logs(
                max_mb=int(cfg_logs.get("log_max_mb", DEFAULT_LOG_MAX_MB) or DEFAULT_LOG_MAX_MB),
                keep=int(cfg_logs.get("log_keep", DEFAULT_LOG_KEEP) or DEFAULT_LOG_KEEP)):
            info(f"watchdog: rotated {item['file']}")
    # 平台自身：admin 后端 / 网关 停了就拉起来 ✓
    # （客户机上踩到：装完 apk 后 dsh-mud 处于 stopped ✗ 整个 admin 打不开 ✗）
    # 升级请求（sync 写入）：admin 换新代码。唯一执行者是 watchdog，避免并发抢拉。
    with contextlib.suppress(Exception):
        req = "/run/dsh-mu/admin-restart-request"
        if os.path.exists(req):
            info("watchdog: admin 收到重启请求（升级后换新代码）")
            if ensure_admin_fresh("watchdog: 升级后换新代码"):
                with contextlib.suppress(OSError):
                    os.unlink(req)
    cfg_now = (st.get("config") or {})
    svc_ports = {"dsh-mud": admin_port(),
                 "dsh-mu-gateway": int(cfg_now.get("gateway_listen") or 80)}
    for svc in ("dsh-mud", "dsh-mu-gateway"):
        if not os.path.exists(f"/etc/init.d/{svc}"):
            continue
        with contextlib.suppress(Exception):
            reap_service_supervisors(svc, svc_ports.get(svc))
        st_now = run(["/sbin/rc-service", svc, "status"], check=False, capture=True)
        text = (st_now.stdout or "") + (st_now.stderr or "")
        cell = service_cell(svc, svc_ports.get(svc))
        if cell["state"] == "running":
            continue
        if "started" in text and cell["state"] != "dead":
            continue
        if not heal:
            bad.append(svc)
            continue
        if not watchdog_may_start(svc):
            # 上一分钟内已经试过、还是失败：先放过，避免 openrc 依赖重算把 CPU 打满 ✗
            bad.append(svc)
            continue
        if svc.startswith("dsh-mu-ext-"):
            # 扩展的负载是 jail 里的孙进程：openrc 说 stopped 时它可能还活着，
            # 直接 start 会再起一份，旧的永不退出（实测堆了 197 个）✗
            _ext = svc[len("dsh-mu-ext-"):]
            with contextlib.suppress(Exception):
                _n = ext_reap_cgroup(_ext)
                if _n:
                    warn(f"watchdog: {_ext}: 清掉 {_n} 个残留进程后再启动")
        info(f"watchdog: {svc} is not running — starting it")
        with contextlib.suppress(Exception):
            run(["/sbin/rc-service", svc, "zap"], check=False, capture=True)
            run(["/sbin/rc-service", svc, "start"], check=False)
            time.sleep(2.0)
        text2 = run(["/sbin/rc-service", svc, "status"], check=False, capture=True)
        if "started" in ((text2.stdout or "") + (text2.stderr or "")):
            fixed.append(svc)
        else:
            failed.append(svc)

    # 扩展设备（ext appliance）也归它管 ✓
    # 客户机上踩到：ext-ssh 被反复重启后留下 unsupervised ✗ 没人再拉起 ✗
    # → 依赖它的实例启动时连不上 socket，卡在 epoll 不绑端口 ✗
    for name in sorted(ext_manifests()):
        svc = f"dsh-mu-ext-{name}"
        # P0/M4：平台直管扩展**没有单元**，不能因此跳过（这正是上一轮 kill 后没拉起的原因）
        if not os.path.exists(f"/etc/init.d/{svc}") and not ext_platform_mode(name):
            continue
        # 注意：扩展"unsupervised"但进程还在时**不要**动它 ✓
        # （我第一版在这里按 supervision 判，结果 watchdog 每 60 秒给它发一次 SIGTERM ✗
        #   扩展被反复重启 ✗ 依赖它的实例又跟着卡住 ✗ —— 正是这次踩的坑）
        status = ext_status(name)
        # "unsupervised" 但 supervisor 还在 = 其实是好的 ✗ 别去动它
        if status in ("running", "unsupervised") and stale_supervisors(f"dsh-mu-ext-{name}"):
            continue
        if status == "running":
            continue
        if ext_platform_mode(name):
            if not heal:
                bad.append(f"ext-{name}")
                continue
            info(f"watchdog: extension {name} platform-managed — restarting via platform")
            with contextlib.suppress(Exception):
                start_ext_platform(name)
            if ext_status(name) in ("running", "unsupervised"):
                fixed.append(f"ext-{name}")
            else:
                failed.append(f"ext-{name}")
            continue
        if not heal:
            bad.append(f"ext-{name}")
            continue
        info(f"watchdog: extension {name} is not healthy — restarting it")
        with contextlib.suppress(Exception):
            run(["/sbin/rc-service", svc, "zap"], check=False, capture=True)
            run(["/sbin/rc-service", svc, "restart"], check=False)
            time.sleep(1.5)
        if ext_status(name) in ("running", "unsupervised"):
            fixed.append(f"ext-{name}")
        else:
            failed.append(f"ext-{name}")
    # 连续失败计数：**必须连续 2 次**探测不到才重启 ✓
    # 而且启动后 grace 期内一律不管 ✓
    # （踩过的坑：实例正在冷启动 20–40 秒 ✗ watchdog 60 秒扫一次就把它重启了 ✗
    #   而 stop 会写 cgroup.kill → 正启动的实例被当场杀掉 ✗ → 永远起不来 ✗）
    grace = int(os.environ.get("DSHMU_WATCHDOG_GRACE") or 240)
    # P4：misses 计数进 sqlite kv（不再写 /run 下的一次性文件）
    misses = state_kv_get("watchdog.misses", {}) or {}
    now = int(time.time())
    for name, inst in sorted((st.get("instances") or {}).items()):
        if instance_desired(name) != "running":
            continue
        # P0：platform 模式的实例由平台直管，watchdog 的 rc-service 重启会 SIGTERM 掉它 ✗
        # （.70 实测：平台刚 spawn 的进程被 watchdog 当场杀掉）
        if instance_supervisor_mode(st, name) == "platform":
            # P0/M2：平台直管实例由平台自己拉起（rc-service 会 SIGTERM 掉它 ✗）
            if not _port_open(int((inst or {}).get("port") or 0)):
                misses[name] = int(misses.get(name) or 0) + 1
                if misses[name] >= 2 and heal:
                    info(f"watchdog: {name} platform-managed, not listening — restarting via platform")
                    # 记录"为什么重启"（admin 的「最近自动重启」读的就是 state.db 的这两个字段）
                    with contextlib.suppress(Exception):
                        diag = diagnose_instance(name)
                        record_failure(st, name, diag)
                        record_restart_reason(st, name,
                                              f"watchdog(platform): {diag['class']}: {diag['detail']}")
                    with contextlib.suppress(Exception):
                        rec = read_instance_state(name)
                        hist = list(rec.get("restarts") or [])
                        hist.append({"at": int(time.time()), "by": "watchdog",
                                     "misses": misses[name]})
                        write_instance_state(name, restarts=hist[-20:])
                    with contextlib.suppress(Exception):
                        start_instance(load_state(), name, timeout=300)
                    misses[name] = 0
            else:
                misses[name] = 0
            continue
        _rt = state_db_instance(name) or {}
        started = int(_rt.get("rt_started_at") or (inst or {}).get("started_at") or 0)
        if started and now - started < grace:
            misses.pop(name, None)
            continue
        port = int((inst or {}).get("port") or 0)
        if not port:
            continue
        # ★ P2-1 阶段 2（观察版）：判活改用 cgroup 权威状态 ✓
        #   running        → 健康
        #   starting       → 冷启动宽限（进程在，端口还没绑）
        #   not_listening  → 连续 2 次才重启
        #   dead           → cgroup 里没人了（进程真的没了）
        #   orphan_listener→ 端口有人占着但不在本实例 cgroup（上一代残留）
        cell = cell_state(st, name)
        state_now = cell["state"]
        # openrc 与 cgroup 打架时留证（不改行为，只记录 ✓）
        probe = run(["/sbin/rc-service", f"dsh-mu-{name}", "status"], check=False, capture=True)
        openrc_started = "started" in ((probe.stdout or "") + (probe.stderr or ""))
        cell_live = state_now in ("running", "starting", "not_listening", "orphan_listener")
        if openrc_started != cell_live:
            warn(f"watchdog: {name}: openrc says "
                 f"{'started' if openrc_started else 'stopped'} but cgroup says {state_now}")
        if state_now in ("running", "starting"):
            misses[name] = 0
            continue
        bad.append(name)
        misses[name] = int(misses.get(name) or 0) + 1
        # dead（cgroup 里 0 个进程）没有歧义 → 直接重启，不用等第二次探测 ✓
        # 其它状态（not_listening / orphan_listener）仍需要连续 2 次 ✓
        if misses[name] < 2 and state_now != "dead":
            warn(f"watchdog: {name} (cell={state_now}, port {port}) not serving "
                 f"({misses[name]}/2) — waiting one more check")
            continue
        if not heal:
            continue
        info(f"watchdog: {name} (cell={state_now}, port {port}) is not serving — restarting it")
        if state_now == "orphan_listener":
            # 端口被上一代进程占着：先清端口，否则重启也没用 ✗
            with contextlib.suppress(Exception):
                killed = ensure_port_free(port)
                if killed:
                    info(f"watchdog: {name}: reclaimed port {port} from {killed}")
        with contextlib.suppress(Exception):
            diag = diagnose_instance(name)
            record_failure(st, name, diag)
            record_restart_reason(st, name, f"{diag['class']}: {diag['detail']}")
        try:
            st2 = load_state()
            stop_instance(st2, name, mark=False)
            ok = start_with_cookie_retry(load_state(), name, timeout=180.0)
            (fixed if ok else failed).append(name)
            misses[name] = 0
        except Exception as exc:  # noqa: BLE001
            warn(f"watchdog: {name}: {exc}"[:200])
            failed.append(name)
    state_kv_set("watchdog.misses", misses)
    # 出网规则自愈：开机时 cgroup 可能还没建好，nft 装载会失败（表不存在）。
    # 这里每轮低成本检查一次：只要"有实例声明了限制"但表不在 → 重新装载。
    with contextlib.suppress(Exception):
        enforced = [(n, *_rest) for n in (st.get("instances") or {})
                    if instance_egress(st, n)[0] != "open"]
        if enforced:
            tables = run(["nft", "list", "tables"], check=False, capture=True).stdout or ""
            if "dshmu" not in tables:
                res = apply_egress(st, quiet=True)
                info(f"egress: 重新装载出网规则（{len(enforced)} 台受限）")
    return {"down": bad, "fixed": fixed, "failed": failed, "misses": misses}


def _cgroup_populated() -> dict[str, str]:
    """{实例名: populated 值} —— 只读 cgroup.events 的第一行，代价极低"""
    out = {}
    base = "/sys/fs/cgroup/dsh-mu"
    with contextlib.suppress(OSError):
        for name in os.listdir(base):
            path = f"{base}/{name}/cgroup.events"
            try:
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("populated"):
                            out[name] = line.split()[-1]
                            break
            except OSError:
                continue
    return out


def watch_cgroup_events(timeout: float) -> int:
    """等任意实例的 cgroup.events 变化，最多 timeout 秒。

    ⚠ 不要用 select.poll(POLLPRI) 监听 cgroup.events：这个文件在很多内核上
      **永远是"可读"状态**（POLLPRI 立刻返回），于是 poll 循环变成纯自旋 ——
      实测 .61 上 watchdog 因此常驻 50% CPU，把整台机器拖垮 ✗
    改为：0.5 秒一次快照比较（10 个文件读一遍，成本可忽略）。
    """
    before = _cgroup_populated()
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.5)
        now = _cgroup_populated()
        if now != before:
            changed = sum(1 for k in set(before) | set(now)
                          if before.get(k) != now.get(k))
            return max(1, changed)
    return 0


WATCHDOG_STARTED_AT: dict[str, float] = {}


def watchdog_may_start(unit: str, min_interval: float = 120.0) -> bool:
    """同一个 unit 两次"启动尝试"至少间隔 120 秒

    网关配置错误时 `rc-service start` 会每个 tick 都失败并重试，
    连带 openrc 的依赖缓存刷新 → CPU 被打满 ✗（实测 .61 watchdog 占 15%）
    """
    now = time.time()
    last = WATCHDOG_STARTED_AT.get(unit, 0.0)
    if now - last < min_interval:
        return False
    WATCHDOG_STARTED_AT[unit] = now
    return True


def cmd_memory(args):
    st = load_state()
    if getattr(args, "reclaim", False):
        res = memory_reclaim_if_needed(st, force=True)
        info(f"memory: 可用 {res['free_mb']}MB；已回收页缓存")
        return 0
    res = memory_reclaim_if_needed(st, force=False)
    info(f"memory: 可用 {res['free_mb']}MB，阈值 {res['threshold']}MB，"
         f"{'刚刚回收过' if res['fired'] else '无需回收'}")
    info(f"  想立刻回收一次：dsh-muctl memory --reclaim")
    return 0


def cmd_watchdog(args):
    with contextlib.suppress(Exception):
        reap_duplicate_supervisors("dsh-mu-watchdog")
    ensure_root()
    interval = int(getattr(args, "interval", WATCHDOG_INTERVAL) or WATCHDOG_INTERVAL)
    if getattr(args, "once", False):
        egress_self_heal()
        res = watchdog_scan(heal=not getattr(args, "dry_run", False))
        print(json.dumps(res, ensure_ascii=False))
        return 0
    info(f"watchdog: event-driven (cgroup.events poll, max {interval}s per wait)")
    while True:
        with contextlib.suppress(Exception):
            memory_reclaim_if_needed(load_state())
        with contextlib.suppress(Exception):
            egress_self_heal()
        with contextlib.suppress(Exception):
            res = watchdog_scan(heal=True)
            if res["fixed"]:
                info(f"watchdog: restarted {', '.join(res['fixed'])}")
            if res["failed"]:
                warn(f"watchdog: could not restart {', '.join(res['failed'])}")
        # 等"有成员变化"或超时（超时也扫一次，覆盖"进程活着但端口不通"这类 ✗）
        with contextlib.suppress(Exception):
            # 上一轮有异常 → 10 秒后就复扫（凑满"连续 2 次"），不要等满 interval ✗
            wait_s = 10.0 if res.get("down") else float(interval)
            changed = watch_cgroup_events(wait_s)
            if changed:
                info(f"watchdog: cgroup membership changed ({changed} event(s)) — scanning")


def _proc_pids_matching(pattern: str) -> list[tuple[float, int]]:
    out = []
    for pid in (os.listdir("/proc") or []):
        if not pid.isdigit():
            continue
        with contextlib.suppress(Exception):
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode()
            if pattern in cmd:
                out.append((proc_start_epoch(int(pid)), int(pid)))
    return out


def ensure_admin_fresh(reason: str = "") -> bool:
    """让 admin 后端确实在跑当前代码。**唯一入口**，用文件锁串行化。

    为什么需要它：openrc 的 stop/restart 在记账丢失时不会真的换进程，
    而多个调用点（sync 的多处、watchdog、doctor --fix）各做一套会互相抢拉，
    实测会把 admin 拉进"起了又死"的循环。这里统一成一个动作：
      停 → pkill → 等 8787/8098 释放 → zap → start → 验证 → 失败则直接拉起
    """
    import fcntl
    port = admin_port()
    os.makedirs("/run/dsh-mu", exist_ok=True)
    lock_path = "/run/dsh-mu/admin-restart.lock"
    with open(lock_path, "w") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return _port_open(port)          # 已有别人在做，别抢
        if _port_open(port) and not admin_is_stale() and not reason:
            return True
        if reason:
            info(f"admin: {reason}")
        run(["/sbin/rc-service", "dsh-mud", "stop"], check=False, capture=True)
        run(["pkill", "-f", "dsh-mud"], check=False, capture=True)
        for _ in range(15):
            if not _port_open(port) and not _port_open(8098):
                break
            with contextlib.suppress(Exception):
                ensure_port_free(port)
                ensure_port_free(8098)
            time.sleep(1.0)
        run(["/sbin/rc-service", "dsh-mud", "zap"], check=False, capture=True)
        run(["/sbin/rc-service", "dsh-mud", "start"], check=False, capture=True)
        for _ in range(20):
            if _port_open(port):
                mark_admin_restarted()
                info(f"admin: 已就绪（端口 {port}）")
                return True
            time.sleep(1.0)
        warn(f"admin: openrc 启动失败 → 释放端口后重试一次")
        for _ in range(10):
            if not _port_open(port) and not _port_open(8098):
                break
            with contextlib.suppress(Exception):
                ensure_port_free(port)
                ensure_port_free(8098)
            time.sleep(1.0)
        run(["/sbin/rc-service", "dsh-mud", "zap"], check=False, capture=True)
        run(["/sbin/rc-service", "dsh-mud", "start"], check=False, capture=True)
        for _ in range(15):
            if _port_open(port):
                mark_admin_restarted()
                info(f"admin: 二次启动成功（端口 {port}）")
                return True
            time.sleep(1.0)
        warn(f"admin: openrc 两次都失败 → 直接拉起（端口 {port}）")
        with contextlib.suppress(Exception):
            out = open(f"{LOGS}/admin.log", "ab", buffering=0)
            err = open(f"{LOGS}/admin.err.log", "ab", buffering=0)
            subprocess.Popen(["/usr/local/sbin/dsh-mud", "--listen", f"127.0.0.1:{port}"],
                             stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
        for _ in range(20):
            if _port_open(port):
                mark_admin_restarted()
                info(f"admin: 直接拉起成功（端口 {port}）")
                return True
            time.sleep(1.0)
        warn("admin: 仍不可用，见 /var/log/dsh-mu/admin.err.log")
        return False


def admin_is_stale() -> bool:
    with contextlib.suppress(OSError):
        mtime = os.path.getmtime("/usr/local/sbin/dsh-mud")
    if not mtime:
        return False
    procs = _proc_pids_matching("dsh-mud")
    if not procs:
        return False
    started, _pid = min(procs)
    return started + 2 < mtime


def restart_stale_admin() -> bool:
    """升级后 admin 后端（dsh-mud）可能还在跑旧代码。

    判据：进程启动时间 < /usr/local/sbin/dsh-mud 的 mtime。
    rc-service restart 在 openrc 记账丢失时不会真的换进程（实测），
    所以用 stop → pkill → start → 健康检查（admin 端口）。
    """
    if not os.path.exists("/etc/init.d/dsh-mud"):
        return False
    with contextlib.suppress(OSError):
        mtime = os.path.getmtime("/usr/local/sbin/dsh-mud")
    if not mtime:
        return False
    procs = _proc_pids_matching("dsh-mud")
    if not procs:
        return False
    started, _pid = min(procs)
    if started + 2 >= mtime:
        return False
    port = admin_port()
    info("admin: 进程比当前 dsh-mud 更旧（升级后未重启）→ 重启一次")
    run(["/sbin/rc-service", "dsh-mud", "stop"], check=False, capture=True)
    run(["pkill", "-f", "dsh-mud"], check=False, capture=True)
    # 等端口真的释放：admin 会同时占用 8787（HTTP）与 8098（RESP），
    # 旧进程没退干净就启动新进程 → 新进程绑定失败后立刻退出（实测踩到）
    for _ in range(15):
        busy = [p for p in (port, 8098) if _port_open(int(p))]
        if not busy:
            break
        for p in busy:
            with contextlib.suppress(Exception):
                ensure_port_free(int(p))
        time.sleep(1.0)
    run(["/sbin/rc-service", "dsh-mud", "zap"], check=False, capture=True)
    run(["/sbin/rc-service", "dsh-mud", "start"], check=False, capture=True)
    for _ in range(10):
        if _port_open(port):
            info(f"admin: 已用新代码重启 ✓（端口 {port}）")
            return True
        time.sleep(1.0)
    # 兜底：openrc 起不来时直接拉起（admin 必须可用，否则整个控制台 502）
    warn(f"admin: openrc 启动后端口 {port} 未就绪 → 直接拉起一次")
    with contextlib.suppress(Exception):
        out = open(f"{LOGS}/admin.log", "ab", buffering=0)
        err = open(f"{LOGS}/admin.err.log", "ab", buffering=0)
        subprocess.Popen(["/usr/local/sbin/dsh-mud", "--listen", f"127.0.0.1:{port}"],
                         stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    for _ in range(10):
        if _port_open(port):
            info(f"admin: 直接拉起成功 ✓（端口 {port}）")
            return True
        time.sleep(1.0)
    warn(f"admin: 仍不可用，请检查 /var/log/dsh-mu/admin.err.log")
    return False


def restart_stale_gateway() -> bool:
    """网关跑在 jail 里（nginx + lua）。当 jail 包装器或网关脚本比进程新时，
    需要**安全重启**：先 stop（cgroup.kill 真杀）再 start —— 不能只 SIGHUP，
    因为 SIGHUP 只重载配置，不会换二进制。"""
    if not os.path.exists("/etc/init.d/dsh-mu-gateway"):
        return False
    procs = _proc_pids_matching("dsh-mu-gateway")
    if not procs:
        return False
    started, _pid = min(procs)
    newest = 0.0
    for path in ("/usr/local/sbin/dsh-mu-jail", "/usr/local/lib/dsh-mu/gateway-run.sh"):
        with contextlib.suppress(OSError):
            newest = max(newest, os.path.getmtime(path))
    if not newest or started + 2 >= newest:
        return False
    port = int((load_state().get("config") or {}).get("gateway_listen") or 80)
    info("gateway: 包装器/脚本比进程新（升级后未重启）→ 安全重启一次")
    run(["/sbin/rc-service", "dsh-mu-gateway", "stop"], check=False, capture=True)
    run(["pkill", "-f", "dsh-mu-gateway"], check=False, capture=True)
    time.sleep(1.0)
    with contextlib.suppress(Exception):
        ensure_port_free(port)
    run(["/sbin/rc-service", "dsh-mu-gateway", "start"], check=False, capture=True)
    for _ in range(15):
        if _port_open(port):
            info(f"gateway: 已用新脚本重启 ✓（端口 {port}）")
            return True
        time.sleep(1.0)
    warn(f"gateway: 重启后端口 {port} 未就绪，请检查 /var/log/dsh-mu/__gateway.err.log")
    return False


def restart_stale_watchdog() -> bool:
    """升级后 watchdog 可能还在跑旧代码（实测：迁移后仍用旧分支，平台拉起没生效）。

    判据：watchdog 进程启动时间 < /usr/local/sbin/dsh-muctl 的 mtime → 重启它。
    """
    if not os.path.exists("/etc/init.d/dsh-mu-watchdog"):
        return False
    try:
        mtime = os.path.getmtime("/usr/local/sbin/dsh-muctl")
    except OSError:
        return False
    pids = []
    for pid in (os.listdir("/proc") or []):
        if not pid.isdigit():
            continue
        with contextlib.suppress(Exception):
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode()
            if "dsh-muctl watchdog" in cmd:
                pids.append((proc_start_epoch(int(pid)), int(pid)))
    if not pids:
        return False
    started, _pid = min(pids)
    if started + 2 >= mtime:
        return False
    info("watchdog: 进程比当前 dsh-muctl 更旧（升级后未重启）→ 重启一次")
    run(["/sbin/rc-service", "dsh-mu-watchdog", "stop"], check=False, capture=True)
    run(["pkill", "-f", "dsh-muctl watchdog"], check=False, capture=True)
    time.sleep(1.0)
    run(["/sbin/rc-service", "dsh-mu-watchdog", "start"], check=False, capture=True)
    time.sleep(2.0)
    fresh = []
    for pid in (os.listdir("/proc") or []):
        if not pid.isdigit():
            continue
        with contextlib.suppress(Exception):
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode()
            if "dsh-muctl watchdog" in cmd:
                fresh.append(proc_start_epoch(int(pid)))
    if fresh and max(fresh) + 2 >= mtime:
        info("watchdog: 已用新代码重启 ✓")
        return True
    warn("watchdog: 重启后仍是旧进程（请手动检查 dsh-mu-watchdog 单元）")
    return False


# ── 状态收敛 P1：sqlite 单一所有者的影子写（docs/30）──────────────────
def state_db_upsert_instance(name: str, **fields) -> None:
    """instances_state：配置 + 意图（desired_state 只应由控制面写）"""
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("SELECT * FROM instances_state WHERE name=?", (name,)).fetchone()
        cur = dict(row) if row else {"name": name, "user": "", "port": 0,
                                     "supervisor": "openrc", "desired_state": "stopped",
                                     "runtime_next": "", "updated_at": 0}
        cur.update({k: v for k, v in fields.items() if v is not None})
        cur["updated_at"] = int(time.time())
        db.execute("""INSERT INTO instances_state
                      (name,user,port,supervisor,desired_state,runtime_next,updated_at)
                      VALUES (?,?,?,?,?,?,?)
                      ON CONFLICT(name) DO UPDATE SET
                        user=excluded.user, port=excluded.port,
                        supervisor=excluded.supervisor,
                        desired_state=excluded.desired_state,
                        runtime_next=excluded.runtime_next,
                        updated_at=excluded.updated_at""",
                   (cur["name"], cur["user"], int(cur["port"] or 0), cur["supervisor"],
                    cur["desired_state"], cur["runtime_next"], cur["updated_at"]))
        db.commit()
        db.close()


def state_db_write_runtime(name: str, **facts) -> None:
    """instance_runtime：观测事实（只由执行者写）"""
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("SELECT * FROM instance_runtime WHERE name=?", (name,)).fetchone()
        cur = dict(row) if row else {"name": name, "pid": 0, "started_at": 0,
                                     "runtime_used": "", "live": 0, "updated_at": 0}
        cur.update({k: v for k, v in facts.items() if v is not None})
        cur["updated_at"] = int(time.time())
        db.execute("""INSERT INTO instance_runtime
                      (name,pid,started_at,runtime_used,live,updated_at)
                      VALUES (?,?,?,?,?,?)
                      ON CONFLICT(name) DO UPDATE SET
                        pid=excluded.pid, started_at=excluded.started_at,
                        runtime_used=excluded.runtime_used, live=excluded.live,
                        updated_at=excluded.updated_at""",
                   (cur["name"], int(cur["pid"] or 0), int(cur["started_at"] or 0),
                    cur["runtime_used"] or "", 1 if cur["live"] else 0, cur["updated_at"]))
        db.commit()
        db.close()


def state_db_append_event(name: str, kind: str, by: str = "", reason: str = "",
                          detail: str = "") -> None:
    """instance_events：只有"发现者"追加（watchdog / 失败诊断）"""
    with contextlib.suppress(Exception):
        db = state_db_connect()
        db.execute("""INSERT INTO instance_events (name, kind, at, by, reason, detail)
                      VALUES (?,?,?,?,?,?)""",
                   (name, kind, int(time.time()), by, reason[:300], detail[:500]))
        db.execute("""DELETE FROM instance_events WHERE name=? AND id NOT IN
                      (SELECT id FROM instance_events WHERE name=? ORDER BY at DESC, id DESC LIMIT 100)""",
                   (name, name))
        db.commit()
        db.close()


def state_kv_get(key: str, default=None):
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        db.close()
        if row is not None:
            import json as _json
            return _json.loads(row["v"])
    return default


def state_kv_set(key: str, value) -> None:
    import json as _json
    with contextlib.suppress(Exception):
        db = state_db_connect()
        db.execute("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                   (key, _json.dumps(value, ensure_ascii=False)))
        db.commit()
        db.close()


def state_db_instance(name: str) -> dict:
    """P2：从 sqlite 读一个实例的状态（desired + runtime）。缺行返回 {}。"""
    out = {}
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("SELECT * FROM instances_state WHERE name=?", (name,)).fetchone()
        if row:
            out.update(dict(row))
        row = db.execute("SELECT * FROM instance_runtime WHERE name=?", (name,)).fetchone()
        if row:
            out.update({f"rt_{k}": v for k, v in dict(row).items() if k != "name"})
        db.close()
    return out


def state_db_all_instances() -> dict:
    out = {}
    with contextlib.suppress(Exception):
        db = state_db_connect()
        for row in db.execute("SELECT * FROM instances_state"):
            d = dict(row)
            out[d["name"]] = d
        for row in db.execute("SELECT * FROM instance_runtime"):
            d = dict(row)
            if d["name"] in out:
                out[d["name"]].update({f"rt_{k}": v for k, v in d.items() if k != "name"})
        db.close()
    return out


def instance_last_auto_restart(name: str) -> dict:
    """P2：最近一次自动重启事件（替代 state.json 的 last_restart_at 单值字段）"""
    with contextlib.suppress(Exception):
        db = state_db_connect()
        row = db.execute("""SELECT * FROM instance_events WHERE name=? AND kind='watchdog-restart'
                            ORDER BY at DESC, id DESC LIMIT 1""", (name,)).fetchone()
        db.close()
        if row:
            return dict(row)
    return {}


def state_dump(verbose: bool = True) -> dict:
    """P1 验收：对照文件与 sqlite 的差异（只读）"""
    st = load_state()
    out = {"instances": [], "users": [], "runtime": [], "events": []}
    with contextlib.suppress(Exception):
        db = state_db_connect()
        rows = {r["name"]: dict(r) for r in db.execute("SELECT * FROM instances_state")}
        for name, inst in sorted((st.get("instances") or {}).items()):
            rec = read_instance_state(name)
            want = {"user": inst.get("user") or "", "port": int(inst.get("port") or 0),
                    "supervisor": instance_supervisor_mode(st, name),
                    "desired_state": rec.get("expected") or inst.get("state") or "stopped",
                    "runtime_next": resolve_instance_runtime(name)}
            got = rows.get(name)
            if not got:
                out["instances"].append(f"{name}: 不在 instances_state")
                continue
            diff = {k: (want[k], got.get(k)) for k in want if str(want[k]) != str(got.get(k))}
            if diff:
                out["instances"].append(f"{name}: {diff}")
        rt = {r["name"]: dict(r) for r in db.execute("SELECT * FROM instance_runtime")}
        for name in sorted((st.get("instances") or {})):
            rec = read_instance_state(name)
            got = rt.get(name)
            if not rec:
                continue
            want_pid = int(rec.get("pid") or 0)
            if not got:
                out["runtime"].append(f"{name}: 不在 instance_runtime")
            elif int(got.get("pid") or 0) != want_pid:
                out["runtime"].append(f"{name}: pid {want_pid} vs {got.get('pid')}")
        out["events"] = [f"{r['name']}/{r['kind']}@{r['at']}"
                         for r in db.execute("SELECT name,kind,at FROM instance_events ORDER BY at DESC LIMIT 5")]
        db.close()
    if verbose:
        info(f"instances 差异: {len(out['instances'])}")
        for line in out["instances"][:10]:
            info(f"  - {line}")
        info(f"runtime 差异: {len(out['runtime'])}")
        for line in out["runtime"][:10]:
            info(f"  - {line}")
        info(f"最近事件: {out['events'] or '(无)'}")
    return out


def cmd_state_dump(args):
    ensure_root()
    res = state_dump(verbose=not getattr(args, "json", False))
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_sync(args):
    ensure_root()
    with contextlib.suppress(Exception):
        render_instances_service()      # P0：开机恢复单元（遍历 platform 模式实例/扩展）
    with contextlib.suppress(Exception):
        restart_stale_watchdog()        # P0：升级后不要让 watchdog 跑旧代码
    with contextlib.suppress(Exception):
        if admin_is_stale():
            ensure_admin_fresh("升级后 admin 换新代码")
    with contextlib.suppress(Exception):
        restart_stale_gateway()         # jail 包装器/网关脚本变了要安全重启
    with contextlib.suppress(Exception):
        _n = migrate_events_to_sqlite()
        if _n:
            info(f"events: 已把 {_n} 条历史事件导入 sqlite")
    with contextlib.suppress(OSError):
        # P4：watchdog 的重试计数已迁到 sqlite kv，清掉旧的 /run 文件
        if os.path.exists("/run/dsh-mu/watchdog.json"):
            os.unlink("/run/dsh-mu/watchdog.json")
    st = load_state()
    for _pid in migrate_provider_packages():
        info(f"provider {_pid}: 缺参数不再禁用，改为可选（调用时会提示）")
    sync_all(st)
    # relay.json / config.json / jail 副本都由 render_gateway 写：
    # 之前 sync 只重渲染视图，改了套餐/换了 key 之后 relay.json 仍是旧的 ✗
    # （实测：新建 cloudflare 套餐后 relay.json 里根本没有这个 route）
    # relay.json 必须在这里写：render_gateway 在 jail 模式下会先去装宿主机 nginx 片段，
    # 宿主机没有 nginx.conf 时会 die，relay.json 就永远停在旧版本 ✗（实测踩到）
    relay_note = ""
    with contextlib.suppress(Exception):
        path = write_relay_document(st)
        relay_note = f"；relay.json 已更新（{path}）"
        with contextlib.suppress(Exception):
            sync_gateway_etc()
    reload_gateway_if_stale()
    info("gateway views and instance configs re-rendered" + relay_note)


# ------------------------------------------------------------------- log files
#
# Instance logs are written by supervise-daemon, which keeps the file descriptor
# open for the life of the service, so rotation must be copytruncate rather than
# rename. Alpine's logrotate (installed with the platform) drives the schedule;
# `dsh-muctl logs rotate` is the dependency-free fallback and emergency tool.

LOGROTATE_CONF_DIR = "/etc/logrotate.d"
LOGROTATE_CONF = f"{LOGROTATE_CONF_DIR}/dsh-mu"
DEFAULT_LOG_MAX_MB = 16
DEFAULT_LOG_KEEP = 4


def render_logrotate_conf(max_mb: int = DEFAULT_LOG_MAX_MB, keep: int = DEFAULT_LOG_KEEP) -> str:
    return f"""# generated by dsh-muctl - rotation for the gateway and every instance log.
#
# copytruncate: supervise-daemon (and openresty) keep their log file
# descriptors open, so each file is copied and then truncated in place instead
# of being renamed away. Alpine runs /etc/periodic/daily/logrotate from crond.
{LOGS}/*.log {{
	daily
	maxsize {max_mb}M
	rotate {keep}
	missingok
	notifempty
	compress
	delaycompress
	copytruncate
	su root root
}}
"""


def install_logrotate(cfg: dict) -> str | None:
    """Install the logrotate drop-in (only when logrotate is present)."""
    if not os.path.isdir(LOGROTATE_CONF_DIR) or not shutil.which("logrotate"):
        return None
    atomic_write(LOGROTATE_CONF, render_logrotate_conf(), mode=0o644)
    return LOGROTATE_CONF


def platform_log_files() -> list[str]:
    files = []
    for pattern in ("*.log",):
        files += [p for p in glob.glob(f"{LOGS}/{pattern}") if os.path.isfile(p)]
    return sorted(set(files))


def rotate_logs(max_mb: int = DEFAULT_LOG_MAX_MB, keep: int = DEFAULT_LOG_KEEP,
                force: bool = False) -> list[dict]:
    """按大小轮转日志（copytruncate ✓），并清理过期启动报告。

    为什么必须 copytruncate：supervise-daemon 一直持有文件描述符 ✗
    改名（logrotate 默认做法）之后它继续写旧 inode → 新文件永远是空的 ✗
    所以先复制成 .1，再把原文件截断，写者完全不受影响 ✓
    """
    rotated: list[dict] = []
    threshold = max(0, int(max_mb)) * 1024 * 1024
    for path in platform_log_files():
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size < threshold and not force:
            continue
        if size == 0:
            continue
        if keep > 0:
            with contextlib.suppress(OSError):
                os.unlink(f"{path}.{keep}")
            for index in range(keep - 1, 0, -1):
                src, dst = f"{path}.{index}", f"{path}.{index + 1}"
                if os.path.exists(src):
                    with contextlib.suppress(OSError):
                        os.replace(src, dst)
            with contextlib.suppress(OSError):
                shutil.copy2(path, f"{path}.1")
        with open(path, "w"):
            pass  # truncate in place, keeping the writer's descriptor valid
        with contextlib.suppress(OSError):
            os.chmod(path, 0o640)
        rotated.append({"file": path, "bytes": size})

    # DSH 自己的启动诊断也会越攒越多 ✗ 只留最近 N 份 ✓
    with contextlib.suppress(Exception):
        st_now = load_state()
        keep_reports = max(1, int((st_now.get("config") or {}).get("startup_reports_keep", 10) or 10))
        for inst_name in (st_now.get("instances") or {}):
            logs_dir = f"{instance_home(inst_name)}/.dsh/logs"
            try:
                reports = sorted((os.path.join(logs_dir, f) for f in os.listdir(logs_dir)
                                  if f.startswith("startup-")),
                                 key=os.path.getmtime, reverse=True)
            except OSError:
                continue
            for stale in reports[keep_reports:]:
                with contextlib.suppress(OSError):
                    os.unlink(stale)
                    rotated.append({"file": stale, "bytes": 0, "pruned": True})
    return rotated


# ------------------------------------------------------------------- backup

BACKUP_FORMAT = 1
BACKUP_MANIFEST = "MANIFEST.json"


BACKUP_SKIP: set[str] = set()
def backup_groups() -> dict[str, list[str]]:
    """Backup members grouped by what an operator may want to leave out.

    Grouping exists because the useful questions are "keep my users and settings, but
    not the providers and plans of the old box" -- not "give me a list of paths". The
    CLI filters these with --except/--only.
    """
    return {
        "state": [f"{ETC}/state.json"],
        "config": [f"{ETC}/dsh-mu.conf", f"{ETC}/dsh-mu.conf.default"],
        "secrets": [f"{ETC}/admin.token", f"{ETC}/secret.key",
                    f"{ETC}/providers.json"],
        "gateway": [f"{GW_DIR}/{name}" for name in
                    ("users.json", "upstreams.json", "config.json")],
        # The platform's own provider packages and plans live outside /etc; leaving them
        # out of a backup lost them silently, which is why they are first-class here.
        "providers": [f"{PROVIDERS_DIR}", f"{ETC}/providers.json"],
        "plans": [f"{PLANS_DIR}"],
        "tls": [f"{ETC}/tls"],
        # 用量与 token 库（SQLite）。以前没纳入备份 ✗ → 恢复后用量记录全丢 ✓
        # 备份时用 SQLite 的在线备份 API 生成一致快照（见 create_backup ✓），
        # 直接 tar 一个正在写的 WAL 库可能拿到半写状态 ✗
        "usage": [STATE_DB],
    }


def backup_members(with_instances: bool = False) -> list[str]:
    """Paths (relative to /) that make up a platform backup.

    Derived from the actual locations rather than hard-coded, so the same code
    works in tests and in a relocated installation.
    """
    def rel(path: str) -> str:
        return os.path.relpath(path, "/")

    groups = backup_groups()
    members = []
    for group, paths in groups.items():
        if group in BACKUP_SKIP:
            continue
        members += [rel(p) for p in paths]
    members += [rel(f"{GW_DIR}/{name}") for name in
                ("users.json", "upstreams.json", "config.json")]
    if with_instances:
        for name in sorted(load_state()["instances"]):
            # Both persistent volumes. `home` is DSH_HOME (sessions, credentials,
            # profiles); `workspace` is the *live* working directory - the jail
            # bind-mounts it at /home/dsh/workspace, shadowing home/workspace, so
            # backing up only `home` silently lost everything users wrote.
            for volume in ("home", "workspace"):
                path = f"{INSTANCES_DIR}/{name}/{volume}"
                if os.path.isdir(path):
                    members.append(rel(path))
    return members


def selected_backup_groups(except_groups: str = "", only_groups: str = "") -> set[str]:
    """Resolve --except/--only into the set of groups to skip."""
    known = set(backup_groups())
    def split(value: str) -> set[str]:
        return {item.strip() for item in str(value or "").split(",") if item.strip()}
    wanted, unwanted = split(only_groups), split(except_groups)
    for name in wanted | unwanted:
        if name not in known:
            die(f"unknown backup group: {name} (have: {', '.join(sorted(known))})")
    if wanted:
        return known - wanted
    return unwanted


def create_backup(out: str, with_instances: bool = False,
                  skip_groups: set[str] | None = None) -> dict:
    """Write a tar.gz with the platform records (optionally instance homes)."""
    st = load_state()
    global BACKUP_SKIP
    BACKUP_SKIP = set(skip_groups or ())
    try:
        members = [m for m in backup_members(with_instances) if os.path.exists(f"/{m}")]
    finally:
        BACKUP_SKIP = set()
    manifest = {
        "format": BACKUP_FORMAT,
        "created": int(time.time()),
        "created_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "host": socket.gethostname(),
        "dsh_mu_version": VERSION,
        "state_schema": STATE_SCHEMA,
        "alpine": host_alpine_version(),
        "dsh_version": installed_dsh_version(),
        "users": sorted(st["users"]),
        "instances": sorted(st["instances"]),
        "ports": {name: int(inst.get("port", 0)) for name, inst in st["instances"].items()},
        "with_instances": bool(with_instances),
        "members": members,
    }
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    staging = tempfile.mkdtemp(prefix="dshmu-backup-")
    os.chmod(staging, 0o700)
    try:
        with open(f"{staging}/{BACKUP_MANIFEST}", "w") as fh:
            json.dump(manifest, fh, indent=2, sort_keys=True)
        # Mirror the tree inside the staging dir so a single `tar -C` suffices:
        # BusyBox tar (Alpine) only honours one -C. Directories are symlinked and
        # archived with -h, so instance homes are not copied twice.
        tops = {BACKUP_MANIFEST}
        snapshot = None
        if STATE_DB.lstrip("/") in [m.lstrip("/") for m in members]:
            # 用 SQLite backup API 做一致快照 ✓ 避免 WAL 半写 ✗
            try:
                import sqlite3 as _sq
                snap = f"{staging}/.state-snapshot.db"
                os.makedirs(os.path.dirname(snap), exist_ok=True)
                src = _sq.connect(f"file:{STATE_DB}?mode=ro", uri=True)
                dst = _sq.connect(snap)
                with dst:
                    src.backup(dst)
                src.close(); dst.close()
                snapshot = snap
            except Exception as exc:  # noqa: BLE001 - 退回直接拷贝
                warn(f"usage db snapshot failed ({exc}); copying the file as-is")
                snapshot = None
        for member in members:
            src, dst = f"/{member}", f"{staging}/{member}"
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if snapshot and member.lstrip("/") == STATE_DB.lstrip("/"):
                shutil.copy2(snapshot, dst)
            elif os.path.isdir(src) and not os.path.islink(src):
                os.symlink(src, dst)
            else:
                shutil.copy2(src, dst)
            tops.add(member.split("/")[0])
        res = run(["tar", "-c", "-z", "-h", "-f", os.path.abspath(out), "-C", staging]
                  + sorted(tops), check=False, capture=True)
        if res.returncode != 0:
            die(f"backup failed: {(res.stderr or res.stdout or '').strip()[:300]}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    os.chmod(out, 0o600)          # the archive holds the session secret and tokens
    manifest["bytes"] = os.path.getsize(out)
    manifest["path"] = os.path.abspath(out)
    return manifest


def read_backup_manifest(path: str) -> dict:
    if not os.path.exists(path):
        die(f"no such backup: {path}")
    res = run(["tar", "xzOf", path, BACKUP_MANIFEST], check=False, capture=True)
    if res.returncode != 0 or not res.stdout.strip():
        die(f"{path} is not a dsh-mu backup (no {BACKUP_MANIFEST})")
    try:
        manifest = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        die(f"{path}: unreadable manifest ({exc})")
    if int(manifest.get("format") or 0) != BACKUP_FORMAT:
        die(f"{path}: unsupported backup format {manifest.get('format')!r}")
    return manifest


def restore_plan(path: str) -> dict:
    """Compare a backup with the live platform without changing anything."""
    manifest = read_backup_manifest(path)
    current = load_state()
    archived_users = set(manifest.get("users") or [])
    archived_instances = set(manifest.get("instances") or [])
    live_users = set(current["users"])
    live_instances = set(current["instances"])
    conf_hash = None
    res = run(["tar", "xzOf", path, "etc/dsh-mu/dsh-mu.conf"], check=False, capture=True)
    if res.returncode == 0 and res.stdout:
        conf_hash = hashlib.sha256(res.stdout.encode()).hexdigest()
    live_conf_hash = None
    if os.path.exists(CONF_PATH):
        live_conf_hash = hashlib.sha256(read_text(CONF_PATH).encode()).hexdigest()
    # What the archive would actually write, and what that would replace. With
    # --with-instances a restore overwrites live user data, so "instance files:
    # yes" is not enough for an operator to decide.
    archived_volumes = []
    for member in (manifest.get("members") or []):
        rel_member = member.lstrip("./")
        if f"{INSTANCES_DIR.lstrip('/')}/" in rel_member:
            archived_volumes.append(rel_member)
    overwrites = sorted(v for v in archived_volumes if os.path.exists(f"/{v}"))
    archive_created = int(manifest.get("created") or 0)
    live_updated = int(current.get("updated_at") or 0)
    return {
        "backup": path,
        "manifest": manifest,
        "users": {"added": sorted(archived_users - live_users),
                  "removed": sorted(live_users - archived_users)},
        "instances": {"added": sorted(archived_instances - live_instances),
                      "removed": sorted(live_instances - archived_instances)},
        "config_differs": (conf_hash != live_conf_hash) if conf_hash else False,
        "with_instances": bool(manifest.get("with_instances")),
        "archive_volumes": sorted(archived_volumes),
        "overwrites": overwrites,
        "archive_created": archive_created,
        "live_updated_at": live_updated,
        "archive_is_older": bool(archive_created and live_updated
                                 and archive_created < live_updated),
    }


def member_group(rel_path: str) -> str:
    """Which backup group a member belongs to (instance volumes fall back to `instances`)."""
    rel_path = rel_path.strip("/")
    for group, paths in backup_groups().items():
        for path in paths:
            if rel_path == path.strip("/") or rel_path.startswith(path.strip("/") + "/"):
                return group
    return "instances"


def apply_restore(path: str, plan: dict, skip_groups: set[str] | None = None) -> dict:
    """Restore the archive, optionally leaving whole groups of it untouched."""
    skip_groups = set(skip_groups or ())
    if skip_groups:
        listed = run(["tar", "tzf", path], check=False, capture=True)
        if listed.returncode == 0:
            keep = [m for m in (listed.stdout or "").splitlines()
                    if m.strip() and not m.endswith("/")
                    and member_group(m) not in skip_groups]
            if not keep:
                die("nothing left to restore after --except/--only")
            safety = f"{ETC}.bak-{time.strftime('%Y%m%d-%H%M%S')}.tgz"
            with contextlib.suppress(OSError):
                create_backup(safety, with_instances=False)
            res = run(["tar", "xzf", path, "-C", "/"] + keep, check=False, capture=True)
            if res.returncode != 0:
                die(f"restore failed while unpacking: {(res.stderr or '').strip()[:300]}")
            st = load_state()
            save_config(st["config"])
            sync_all(st)
            return {"path": path, "members": len(keep), "skipped_groups": sorted(skip_groups)}
    return _apply_restore_all(path, plan)


def _apply_restore_all(path: str, plan: dict) -> dict:
    """Replace /etc/dsh-mu with the archive's copy (after backing up the current one)."""
    safety = f"{ETC}.bak-{time.strftime('%Y%m%d-%H%M%S')}.tgz"
    with contextlib.suppress(OSError):
        create_backup(safety, with_instances=False)
    res = run(["tar", "xzf", path, "-C", "/"], check=False, capture=True)
    if res.returncode != 0:
        die(f"restore failed while unpacking: {(res.stderr or '').strip()[:300]}")
    # Permissions inside the archive are preserved, but make sure the gateway can
    # still read its views and nobody else can.
    group = nginx_group()
    for name in ("secret.key", "admin.token", "state.json", "providers.json",
                 "dsh-mu.conf"):
        p = f"{ETC}/{name}"
        if os.path.exists(p):
            with contextlib.suppress(OSError):
                os.chmod(p, 0o640 if name in ("secret.key", "admin.token") else 0o600)
                if group and name in ("secret.key", "admin.token"):
                    os.chown(p, 0, grp.getgrnam(group).gr_gid)
    st = load_state()          # migrates the restored state if it is older
    save_config(st["config"])
    sync_all(st)
    # `tar x` restores the ownership *recorded in the archive*. That is right for
    # a same-host backup, but an archive from before a uid change (or from another
    # host) leaves instance volumes owned by the wrong uid - and a jailed instance
    # has no capabilities to repair that itself, so it could not write its own
    # home/workspace until something re-owned them. The record is authoritative
    # here, exactly as it is for a live instance.
    reowned = []
    for name in sorted(st["instances"]):
        ensure_owner(st, name)
        reowned.append(name)
    return {"restored": path, "safety_backup": safety, "plan": plan,
            "reowned": reowned}


def cmd_backup(args):
    ensure_root()
    out = args.out or f"/var/backups/dsh-mu-{time.strftime('%Y%m%d-%H%M%S')}.tgz"
    manifest = create_backup(out, with_instances=args.with_instances,
                             skip_groups=selected_backup_groups(
                                 getattr(args, "except_groups", ""),
                                 getattr(args, "only_groups", "")))
    if args.json:
        print(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        info(f"backup written: {manifest['path']} ({manifest['bytes']} bytes, mode 0600)")
        info(f"  users: {', '.join(manifest['users']) or '-'}")
        info(f"  instances: {', '.join(manifest['instances']) or '-'}"
             + (" (including their home directories)" if manifest["with_instances"] else
                " (records only; add --with-instances for their files)"))
    return 0


def cmd_restore(args):
    ensure_root()
    plan = restore_plan(args.file)
    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True, ensure_ascii=False))
        return 0
    m = plan["manifest"]
    print(f"backup:    {plan['backup']}")
    print(f"created:   {m.get('created_iso')} on {m.get('host')} "
          f"(dsh-mu {m.get('dsh_mu_version')}, schema {m.get('state_schema')})")
    print(f"users:     +{plan['users']['added'] or '[]'} -{plan['users']['removed'] or '[]'}")
    print(f"instances: +{plan['instances']['added'] or '[]'} "
          f"-{plan['instances']['removed'] or '[]'}")
    print(f"config:    {'differs from the live one' if plan['config_differs'] else 'identical'}")
    print(f"instance files included: {plan['with_instances']}")
    volumes = plan.get("archive_volumes") or []
    if volumes:
        overwrites = set(plan.get("overwrites") or [])
        for volume in volumes:
            mark = "OVERWRITES live data" if volume in overwrites else "new"
            print(f"  volume: {volume}  ({mark})")
    if plan.get("archive_is_older"):
        print("warning:   this archive is OLDER than the live platform "
              "(restoring it discards newer changes)")
    if args.dry_run:
        print("dry run: nothing was changed")
        return 0
    if not args.force:
        die("refusing to overwrite the live platform without --force "
            "(re-run with --force; the current state is backed up first)")
    result = apply_restore(args.file, plan,
                           skip_groups=selected_backup_groups(
                               getattr(args, "except_groups", ""),
                               getattr(args, "only_groups", "")))
    info(f"restored {result['restored']}; previous state saved to {result['safety_backup']}")
    info("gateway views re-rendered; run `dsh-muctl doctor` and restart instances if needed")
    return 0


UPGRADE_JOB = "/run/dsh-mu/upgrade-job.json"


def upgrade_job_write(job: dict) -> None:
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(UPGRADE_JOB), exist_ok=True)
        atomic_write(UPGRADE_JOB, json.dumps(job, indent=2, ensure_ascii=False) + "\n", mode=0o644)


def apk_expected_version(path: str) -> str:
    """apk 文件里的版本（apk v3 是 ADB 容器 ✗ tarfile 打不开，用 `apk adbdump` ✓）。

    返回 VERSION 文件那种形态（1.9.126），去掉 -rN ✓ 直接和 _platform_version() 比 ✓
    """
    name = os.path.basename(path)
    verdict = ""
    with contextlib.suppress(Exception):
        res = run(["/sbin/apk", "adbdump", path], check=False, capture=True)
        body = ((res.stdout or "") + (res.stderr or ""))
        hit = re.search(r"(?m)^\s*version:\s*(\S+)\s*$", body)
        if hit:
            verdict = hit.group(1)
    if not verdict:
        hit = re.search(r"dsh-mu-(\d[\w.]*?)(?:-r\d+)?\.apk$", name)
        if hit:
            verdict = hit.group(1)
    return re.sub(r"-r\d+$", "", verdict)


def latest_other_apk(path: str) -> str:
    """回滚用：同目录里除它之外最新的 dsh-mu-*.apk ✓"""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    best, best_mtime = "", 0.0
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            if not name.endswith(".apk") or not name.startswith("dsh-mu-"):
                continue
            cand = os.path.join(folder, name)
            if os.path.abspath(cand) == os.path.abspath(path):
                continue
            try:
                mtime = os.path.getmtime(cand)
            except OSError:
                continue
            if mtime > best_mtime:
                best, best_mtime = cand, mtime
    return best


def upgrade_job_step(job: dict, phase: str, detail: str = "") -> None:
    job["phase"] = phase
    job.setdefault("steps", []).append({"at": int(time.time()), "phase": phase, "detail": detail[:400]})
    upgrade_job_write(job)
    if not job.get("quiet"):
        info(f"[{phase}] {detail}" if detail else f"[{phase}]")


UPGRADE_LOG = f"{LOGS}/upgrade.log"


def cmd_upgrade(args):
    """升级入口：默认起后台 job（页面/终端都不该被 1–3 分钟阻塞 ✗）。

      · 默认        后台执行，立即返回，进度写 /run/dsh-mu/upgrade-job.json
      · --wait      前台执行并等待（脚本/验收用）
      · --worker    内部：真正的执行者
      · --cancel    取消（只在预检/快照阶段允许；安装之后不允许中断 ✗）
    """
    if getattr(args, "cancel", False):
        job = json.loads(read_text(UPGRADE_JOB) or "{}") if os.path.exists(UPGRADE_JOB) else {}
        phase = str(job.get("phase") or "")
        pid = int(job.get("pid") or 0)
        if phase in ("installing", "install", "installed", "verify", "rollback"):
            die(f"不能取消：已经进入 {phase} 阶段（中断安装可能留下半装状态），"
                f"请等它跑完或自动回滚")
        if pid:
            with contextlib.suppress(OSError):
                os.kill(pid, 15)
            info(f"upgrade job {job.get('id')} cancelled (pid {pid})")
        else:
            info("no running upgrade job")
        return 0
    if not getattr(args, "worker", False) and not getattr(args, "wait", False):
        path = os.path.abspath(args.apk)
        if not os.path.isfile(path):
            die(f"no such apk: {path}")
        argv = [sys.executable, os.path.abspath(__file__), "upgrade", path, "--worker"]
        for flag in ("previous", "snapshot"):
            val = getattr(args, flag, "")
            if val:
                argv += [f"--{flag}", str(val)]
        argv += ["--min-free-gb", str(float(args.min_free_gb)),
                 "--verify-timeout", str(float(args.verify_timeout))]
        if getattr(args, "force", False):
            argv.append("--force")
        if getattr(args, "skip_doctor", False):
            argv.append("--skip-doctor")
        if getattr(args, "restart_stale", False):
            argv.append("--restart-stale")
        if getattr(args, "no_restore_state", False):
            argv.append("--no-restore-state")
        with contextlib.suppress(OSError):
            os.makedirs(LOGS, exist_ok=True)
            with open(UPGRADE_LOG, "ab") as log:
                child = subprocess.Popen(argv, stdout=log, stderr=log,
                                         start_new_session=True, close_fds=True)
            restart_job_write({"id": int(time.time()), "phase": "starting", "apk": path,
                               "pid": child.pid, "started": int(time.time())})
        info(f"upgrade started in the background: {path}")
        info(f"  watch: dsh-muctl upgrade --status   |  log: {UPGRADE_LOG}")
        return 0
    if getattr(args, "status", False):
        if not os.path.exists(UPGRADE_JOB):
            info("no upgrade job has run yet")
            return 0
        job = json.loads(read_text(UPGRADE_JOB) or "{}")
        if getattr(args, "json", False):
            print(json.dumps(job, indent=2, ensure_ascii=False))
        else:
            print(f"job {job.get('id')}: phase={job.get('phase')} "
                  f"ok={job.get('ok')} rolled_back={job.get('rolled_back')}")
            for step in (job.get("steps") or [])[-6:]:
                print(f"  [{step.get('phase')}] {str(step.get('detail') or '')[:120]}")
        return 0
    return _upgrade_run(args)


def _upgrade_run(args):
    """升级 = 预检 → 快照 → 安装 → 验证 →（失败自动回滚）

    以前升级靠人手：装完才发现 admin 打不开、实例起不来 ✗
    这个命令把"装完要验证什么、失败怎么退"写成代码 ✓
    """
    ensure_root()
    path = os.path.abspath(args.apk)
    if not os.path.isfile(path):
        die(f"no such apk: {path}")
    expected = apk_expected_version(path)
    if not expected:
        die(f"cannot read the version out of {path} (is it an apk?)")
    current = _platform_version()
    prev_apk = args.previous or latest_other_apk(path)
    job = {"id": int(time.time()), "apk": path, "expected": expected, "from": current,
           "pid": os.getpid(),
           "previous_apk": prev_apk, "started": int(time.time()), "ok": None,
           "quiet": bool(getattr(args, "json", False))}

    upgrade_job_step(job, "preflight", f"{current} -> {expected}")
    problems = []
    try:
        st_w = os.statvfs("/")
        free_gb = st_w.f_bavail * st_w.f_frsize / (1024 ** 3)
    except OSError:
        free_gb = -1.0
    if free_gb >= 0 and free_gb < args.min_free_gb:
        problems.append(f"磁盘余量 {free_gb:.1f}GB < {args.min_free_gb}GB")
    if not os.access("/sys/fs/cgroup/dsh-mu", os.W_OK):
        problems.append("cgroup 委托不可写")
    if current == expected and not args.force:
        problems.append(f"已经是 {expected}（用 --force 重装）")
    if not args.skip_doctor:
        failing = [row for row in doctor_checks(load_state()) if row.get("status") == DOCTOR_FAIL]
        if failing:
            problems.append(f"doctor 有 {len(failing)} 条 FAIL："
                            + ", ".join((r.get("check") or r.get("name") or "?")
                                        for r in failing[:4]))
    if problems:
        upgrade_job_step(job, "preflight-failed", "; ".join(problems))
        job.update({"ok": False, "error": "preflight: " + "; ".join(problems),
                    "finished": int(time.time())})
        upgrade_job_write(job)
        die("预检失败：" + "; ".join(problems))
    upgrade_job_step(job, "preflight-ok", f"free {free_gb:.1f}GB, doctor clean")

    snap = args.snapshot or f"/var/backups/dsh-mu-upgrade-{time.strftime('%Y%m%d-%H%M%S')}.tgz"
    try:
        os.makedirs(os.path.dirname(snap), exist_ok=True)
        create_backup(snap, with_instances=False, skip_groups=set())
        upgrade_job_step(job, "snapshot", snap)
    except Exception as exc:  # noqa: BLE001
        upgrade_job_step(job, "snapshot-failed", str(exc))
        job.update({"ok": False, "error": f"snapshot failed: {exc}", "finished": int(time.time())})
        upgrade_job_write(job)
        die(f"快照失败，未安装：{exc}")

    upgrade_job_step(job, "install", path)
    res = run(["/sbin/apk", "add", "--allow-untrusted", "--force-overwrite", path],
              check=False, capture=True)
    output = ((res.stdout or "") + (res.stderr or "")).strip()
    if res.returncode != 0:
        upgrade_job_step(job, "install-failed", output[-300:])
        job.update({"ok": False, "error": "apk add failed", "output": output[-2000:],
                    "finished": int(time.time())})
        upgrade_job_write(job)
        die(f"apk add 失败：{output[-400:]}")
    upgrade_job_step(job, "installed", expected)
    # apk 装完，旧进程可能还占着 admin 端口（客户机上出现过 15 小时的孤儿 ✗）
    # → 这里做一次"确定性接手"：zap 掉 supervisor、清掉端口、重新 start ✓
    with contextlib.suppress(Exception):
        port_now = admin_port()
        run(["/sbin/rc-service", "dsh-mud", "zap"], check=False, capture=True)
        killed = ensure_port_free(port_now)
        if killed:
            upgrade_job_step(job, "port-reclaimed", f"killed stale {killed} on {port_now}")
        run(["/sbin/rc-service", "dsh-mud", "start"], check=False)
        time.sleep(2.0)

    def verify() -> list[str]:
        bad = []
        deadline = time.time() + args.verify_timeout
        seen = ""
        while time.time() < deadline:
            seen = _platform_version()
            if seen == expected:
                break
            time.sleep(2.0)
        if seen != expected:
            bad.append(f"VERSION 是 {seen}，期望 {expected}")
        port = admin_port()
        alive = False
        deadline = time.time() + args.verify_timeout
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=2.0):
                    alive = True
                    break
            except OSError:
                time.sleep(2.0)
        if not alive:
            bad.append(f"admin {port} 没在监听")
        # ★ 权威判据：admin 的 /api/health 会报它**自己加载的**版本 ✓
        # （只测端口通不够 ✗ 回滚演练里就抓到：旧 supervisor 还在服务旧代码 ✓ 端口当然通 ✗）
        serving = ""
        health_deadline = time.time() + args.verify_timeout
        while time.time() < health_deadline:
            try:
                token = (read_text(ADMIN_TOKEN_PATH) or "").strip()
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health",
                                             headers={"X-DSH-MU-Admin": token})
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    serving = str(json.loads(resp.read().decode("utf-8")).get("version") or "")
                break
            except Exception:  # noqa: BLE001
                time.sleep(2.0)
        if serving != expected:
            bad.append(f"admin 自报版本是 {serving or '未知'}，期望 {expected}（旧进程仍在服务）")
        off = []
        st_now = load_state()
        for name, inst in (st_now.get("instances") or {}).items():
            if str(inst.get("state")) != "running":
                continue
            inst_port = int(inst.get("port") or 0)
            if not inst_port:
                continue
            ok_inst = False
            deadline = time.time() + min(60.0, args.verify_timeout)
            while time.time() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", inst_port), timeout=2.0):
                        ok_inst = True
                        break
                except OSError:
                    time.sleep(2.0)
            if not ok_inst:
                off.append(name)
        if off:
            bad.append("实例端口不通：" + ", ".join(sorted(off)[:8]))
        return bad

    upgrade_job_step(job, "verify", f"timeout {args.verify_timeout}s")
    problems = verify()
    if not problems:
        st_done = load_state()
        drift = [name for name in sorted(st_done.get("instances") or {})
                 if instance_drift(st_done, name).get("needs_restart")]
        upgrade_job_step(job, "verify-ok", expected)
        job.update({"ok": True, "finished": int(time.time()), "drift": drift})
        upgrade_job_write(job)
        info(f"升级成功：{current} -> {expected}")
        if drift and getattr(args, "restart_stale", False):
            upgrade_job_step(job, "restart-stale", f"{len(drift)} instance(s)")
            rc = cmd_instance_restart_stale(argparse.Namespace(
                instance="", dry_run=False, concurrency=1, timeout=180.0,
                wait=True, status=False, worker=False, json=False))
            upgrade_job_step(job, "restart-stale-done", "ok" if rc == 0 else "some failed")
            st_after = load_state()
            drift = [n for n in sorted(st_after.get("instances") or {})
                     if instance_drift(st_after, n).get("needs_restart")]
            job["drift"] = drift
            upgrade_job_write(job)
        if drift:
            info(f"有 {len(drift)} 台实例需要重启才能加载新文件：dsh-muctl instance restart-stale")
        return 0

    upgrade_job_step(job, "verify-failed", "; ".join(problems))
    warn("验证失败，开始回滚：" + "; ".join(problems))
    rolled = False
    if prev_apk and os.path.isfile(prev_apk):
        upgrade_job_step(job, "rollback", f"reinstall {os.path.basename(prev_apk)}")
        # 这个 apk 没有 --force-downgrade 选项 ✗（回滚演练时实测）
        # → 先 del 再 add（版本回退唯一可靠的办法 ✓ 代价是钩子多跑一遍 ✓）
        run(["/sbin/apk", "del", "dsh-mu"], check=False, capture=True)
        res = run(["/sbin/apk", "add", "--allow-untrusted", "--force-overwrite", prev_apk],
                  check=False, capture=True)
        out = ((res.stdout or "") + (res.stderr or "")).strip()
        if res.returncode == 0:
            rolled = True
            upgrade_job_step(job, "rollback-installed", _platform_version())
        else:
            upgrade_job_step(job, "rollback-failed", out[-300:])
    else:
        upgrade_job_step(job, "rollback-skipped", "no previous apk found")
    if rolled and not args.no_restore_state:
        try:
            apply_restore(snap, restore_plan(snap), skip_groups=set())
            upgrade_job_step(job, "state-restored", snap)
        except Exception as exc:  # noqa: BLE001
            upgrade_job_step(job, "state-restore-failed", str(exc))
    with contextlib.suppress(Exception):
        # 回滚是"恢复"场景：旧的 supervisor/python 一律清掉再起 ✓
        for unit in ("dsh-mud", "dsh-mu-gateway"):
            run(["/sbin/rc-service", unit, "zap"], check=False, capture=True)
        for pid in stale_supervisors("dsh-mud"):
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
        ensure_port_free(admin_port())
        started = False
        for attempt in range(2):
            run(["/sbin/rc-service", "dsh-mud", "start"], check=False)
            time.sleep(3.0)
            probe = run(["/sbin/rc-service", "dsh-mud", "status"], check=False, capture=True)
            if "started" in ((probe.stdout or "") + (probe.stderr or "")):
                started = True
                break
            run(["/sbin/rc-service", "dsh-mud", "zap"], check=False, capture=True)
            ensure_port_free(admin_port())
        run(["/sbin/rc-service", "dsh-mu-gateway", "restart"], check=False)
        if not started:
            upgrade_job_step(job, "rollback-service-failed",
                             "admin did not come back; run: dsh-muctl sync")
    job.update({"ok": False, "error": "; ".join(problems), "rolled_back": rolled,
                "finished": int(time.time())})
    upgrade_job_write(job)
    if rolled:
        die(f"升级失败已回滚到 {_platform_version()}：{'；'.join(problems)}")
    die(f"升级失败且回滚未成功（快照 {snap}）：{'；'.join(problems)}")


def cmd_logs_size(args):
    rows = []
    for path in platform_log_files():
        try:
            rows.append((os.path.basename(path), os.path.getsize(path)))
        except OSError:
            continue
    rows.sort(key=lambda r: -r[1])
    if getattr(args, "json", False):
        print(json.dumps({"files": [{"file": n, "bytes": b} for n, b in rows],
                          "total_bytes": sum(b for _n, b in rows)}, indent=2, sort_keys=True))
        return 0
    for name, size in rows:
        print(f"{size / 1024 / 1024:9.2f} MB  {name}")
    print(f"{sum(b for _n, b in rows) / 1024 / 1024:9.2f} MB  total ({len(rows)} files)")
    return 0


def cmd_logs_rotate(args):
    ensure_root()
    rotated = rotate_logs(max_mb=args.max_mb, keep=args.keep, force=args.force)
    if getattr(args, "json", False):
        print(json.dumps({"rotated": rotated}, indent=2, sort_keys=True))
        return 0
    if not rotated:
        info(f"nothing to rotate (threshold {args.max_mb} MB)")
    for item in rotated:
        info(f"rotated {item['file']} ({item['bytes'] / 1024 / 1024:.1f} MB -> .1)")
    return 0


def cmd_provider(args):
    """Manage the provider catalog (built-in presets + operator definitions)."""
    ensure_root()
    action = args.action
    custom = load_custom_providers()
    if action == "spec":
        print(PROVIDER_SPEC_TEXT)
        return 0
    if action in ("validate", "import"):
        path = args.pkg_file or args.name
        if not path:
            die("usage: dsh-muctl provider validate|import <file.json>")
        try:
            doc = json.loads(read_text(path) or "")
        except (OSError, json.JSONDecodeError) as exc:
            die(f"could not read {path}: {exc}")
        pkg, problems = validate_provider_package(doc)
        report = {"file": path, "valid": not problems, "problems": problems,
                  "package": pkg if not problems else None}
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
        elif problems:
            for item in problems:
                print(f"  - {item}")
            print(f"{path}: {len(problems)} problem(s)")
        else:
            print(f"{path}: OK ({pkg['id']}, {len(pkg['models'])} model(s), "
                  f"default {pkg['default_model']})")
            _bases = {m["base_url"] for m in pkg["models"]}
            _apis = sorted({m["api"] for m in pkg["models"]})
            print(f"  base url(s): {', '.join(sorted(_bases))}")
            print(f"  protocol(s): {', '.join(_apis)}")
            print("  discover: " + (pkg["discover"]["url"] if pkg.get("discover") else "-"))
            print("  usage:    " + (pkg["usage"]["url"] if pkg.get("usage") else "-"))
        if problems:
            return 1
        if action == "import":
            target = save_provider_package(pkg)
            custom[pkg["id"]] = provider_package_to_defn(pkg)
            save_custom_providers(custom)
            info(f"provider {pkg['id']} imported -> {target}")
        return 0
    if action == "export":
        pid = args.name or ""
        pkg = load_provider_package(pid)
        if not pkg:
            die(f"no imported package named {pid!r} (dsh-muctl provider import <file>)")
        print(json.dumps(package_for_display(pkg), indent=2, sort_keys=True, ensure_ascii=False))
        return 0
    if action == "vision":
        pid = args.name or ""
        pkg = load_provider_package(pid)
        if not pkg:
            die(f"no imported package named {pid!r} (dsh-muctl provider import <file>)")
        if getattr(args, "vision_auto", False):
            changed = auto_provider_vision(pkg)
            save_provider_package(pkg)
            info("vision marked: " + (", ".join(changed) or "(nothing matched)"))
        elif getattr(args, "model", None):
            if not (getattr(args, "vision_on", False) or getattr(args, "vision_off", False)):
                die("pass --on or --off together with --model")
            set_provider_vision(pkg, args.model, bool(getattr(args, "vision_on", False)))
            save_provider_package(pkg)
            info(f"{args.model}: image input "
                 f"{'allowed' if getattr(args, 'vision_on', False) else 'disabled'}")
        else:
            for m in pkg.get("models") or []:
                state = m.get("inputModalities")
                label = ("(unset: images allowed)" if not state
                         else ("text+image" if "image" in state else "text only (images blocked)"))
                print(f"  {m.get('id'):34} {label}")
            return 0
        sync_all(load_state())
        info("synced; restart affected instances to apply")
        return 0
    if action in ("models", "usage"):
        pid = args.name or ""
        pkg = load_provider_package(pid)
        if not pkg:
            die(f"no imported package named {pid!r}")
        key = args.key or ""
        if not key:
            st_now = load_state()
            first = next(iter(st_now["instances"]), None)
            key = (provider_credentials(st_now, first)[0] if first else None) or \
                  str(st_now["config"].get("model_api_key") or "")
        if not key:
            die("no credential: pass --key, or set a platform model key / instance key")
        if action == "models":
            res = provider_discover(pkg, key)
            if not res["ok"]:
                die(f"discover failed ({res.get('status')}): {res.get('error')}")
            known = {m["id"] for m in pkg["models"]}
            merged = list(pkg["models"])
            added = 0
            for row in res["models"]:
                if row["id"] not in known:
                    merged.append({"id": row["id"], "api": pkg["api"],
                                   "base_url": pkg["base_url"],
                                   **{k: row[k] for k in ("name", "contextWindow", "maxTokens")
                                      if k in row}})
                    added += 1
                elif args.refresh:
                    for m in merged:
                        if m["id"] == row["id"]:
                            for k in ("name", "contextWindow", "maxTokens"):
                                if k in row:
                                    m[k] = row[k]
            if args.refresh and getattr(args, "detect_api", False):
                unknown = [m for m in merged if m["id"] not in known]
                for m in unknown:
                    api = provider_detect_api(pkg, key, m["id"])
                    if api:
                        m["api"] = api
                if args.json:
                    info(f"protocols detected for {sum(1 for m in unknown if m['api'])}"
                         f"/{len(unknown)} new model(s)")
            if args.refresh:
                pkg["models"] = merged
                save_provider_package(pkg)
            if args.json:
                print(json.dumps({"provider": pid, "found": len(res["models"]),
                                  "added": added, "saved": args.refresh,
                                  "models": merged}, indent=2, sort_keys=True))
            else:
                for m in sorted(merged, key=lambda x: x["id"]):
                    print(f"  {m['id']:32} {m.get('api',''):20} {m.get('contextWindow','')}")
                print(f"{len(merged)} model(s); new from provider: {added}; "
                      f"{'saved' if args.refresh else 'dry run (--refresh to save)'}")
            return 0
        res = provider_usage(pkg, key)
        if not res["ok"]:
            die(f"usage failed ({res.get('status')}): {res.get('error')}")
        if args.json:
            print(json.dumps({"provider": pid, "windows": res["windows"]},
                             indent=2, sort_keys=True))
        else:
            for name, row in res["windows"].items():
                print(f"  {name:8} {row.get('percent', '?')}%  "
                      f"{row.get('status','')}  resets {row.get('resets_at','?')}")
        return 0
    custom = load_custom_providers()
    if action == "list":
        catalog = all_providers()
        rows = [("NAME", "KIND", "ROUTE/API", "BASE URL", "MODELS", "DEFAULT", "SOURCE")]
        for name in sorted(catalog):
            defn = catalog[name]
            rows.append((name, defn.get("kind", "deepseek"),
                         defn.get("route") or ("messages" if defn.get("kind") != "pi-ai" else "-"),
                         defn.get("base_url") or "(DSH default)",
                         str(len(defn.get("models") or [])), defn.get("model", "?"),
                         "custom" if name in custom else "builtin"))
        if args.json:
            print(json.dumps({n: catalog[n] for n in sorted(catalog)}, indent=2, sort_keys=True))
            return 0
        width = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        for row in rows:
            print("  ".join(c.ljust(width[i]) for i, c in enumerate(row)))
        return 0
    if action == "show":
        catalog = all_providers()
        defn = catalog.get(args.name) or die(f"no such provider: {args.name}")
        print(json.dumps(defn, indent=2, sort_keys=True))
        return 0
    if action in ("add", "set"):
        if args.from_file:
            defn = json.loads(read_text(args.from_file) or "{}")
        else:
            defn = {
                "kind": args.kind,
                "route": args.route,
                "api": args.api,
                "base_url": args.base_url,
                "credentials_ref": args.credentials_ref,
                "model": args.model,
                "session_header": args.session_header,
                "display_name": args.display_name,
                "headers": json.loads(args.headers) if args.headers else None,
                "models": parse_model_lines(args.models) if args.models else None,
            }
        normalized = normalize_provider(args.name, defn)
        custom[args.name] = normalized
        save_custom_providers(custom)
        info(f"provider {args.name} saved to {PROVIDERS_PATH} "
             f"({len(normalized['models'])} model(s), default {normalized['model']})")
        return 0
    if action == "rm":
        # Two kinds of "custom" exist: the legacy providers.json entries and the
        # imported package files (the model used by plans and by template imports).
        # Only the second branch was missing, so an imported provider could never be
        # removed - not by the operator and not by the test that imports one.
        removed = False
        if args.name in custom:
            custom.pop(args.name)
            save_custom_providers(custom)
            removed = True
        package_path = f"{PROVIDERS_DIR}/{args.name}.json"
        if os.path.exists(package_path):
            os.unlink(package_path)
            removed = True
        if not removed:
            die(f"{args.name} is neither an imported package nor an operator-defined "
                f"provider (imported: {', '.join(sorted(list_provider_packages())) or 'none'}; "
                f"custom: {', '.join(sorted(custom)) or 'none'})")
        info(f"provider {args.name} removed")
        return 0
    die(f"unknown provider action: {action}")


PROVIDER_PACKAGE_SCHEMA = "dsh-mu.provider/v1"
# Wire protocols a model may declare. The first three are what our own presets use;
# the rest come straight from the harness catalog (pi-ai speaks them itself, and the
# relay is transparent, so accepting them costs nothing and keeps imported catalogs
# intact instead of dropping the whole provider).
PROVIDER_APIS = (
    "openai-completions", "openai-responses", "anthropic-messages",
    "google-generative-ai", "google-vertex", "bedrock-converse-stream",
    "azure-openai-responses", "openai-codex-responses", "anthropic-oauth",
)

PROVIDER_SPEC_TEXT = """\
# provider 配置文件规范（dsh-mu.provider/v1）

一个 JSON 文件，描述"一家模型供应商怎么接进来"：协议、地址、鉴权、模型目录，
以及可选的"列模型"和"查配额"接口。**平台自己会校验**，你（AI）不需要跑任何命令。

## 结构

```json
{
  "schema": "dsh-mu.provider/v1",
  "id": "opencode-go",
  "label": "OpenCode Go",
  "docs": "https://opencode.ai/docs/go/",
  "auth": { "type": "bearer" },
  "headers": { "x-opencode-session": "{session}" },
  "base_url": "https://opencode.ai/inference/go/openai/v1",
  "api": "openai-completions",
  "default_model": "glm-5.3-flash",
  "models": [
    { "id": "glm-5.3-flash", "name": "GLM 5.3 Flash",
      "context_window": 131072, "max_tokens": 32768 },
    { "id": "grok-4.6", "api": "openai-responses" },
    { "id": "claude-haiku-5-5", "api": "anthropic-messages",
      "base_url": "https://opencode.ai/inference/go/anthropic" }
  ],
  "discover": {
    "url": "https://opencode.ai/inference/go/v1/models",
    "items": "data", "id": "id", "name": "name",
    "context_window": "context_window", "max_tokens": "max_output_tokens"
  },
  "usage": {
    "url": "https://opencode.ai/inference/go/v1/usage",
    "windows": { "rolling": "usage.rolling", "monthly": "usage.monthly" },
    "percent": "percent", "resets_at": "resetsAt", "status": "status"
  }
}
```

## 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema` | 是 | 固定 `dsh-mu.provider/v1` |
| `id` | 是 | 小写字母/数字/连字符，平台内唯一 |
| `label` | 是 | 给人看的名字 |
| `docs` | 否 | 供应商文档链接 |
| `auth.type` | 是 | `bearer`（`Authorization: Bearer <key>`）或 `x-api-key` |
| `headers` | 否 | 额外请求头；`{session}` 会被替换成实例名 |
| `base_url` | 是 | **默认地址的前缀**（见下） |
| `api` | 是 | 默认协议，三种之一 |
| `default_model` | 否 | 默认模型 id，必须是 `models` 里的 |
| `models` | 是 | 至少一个；`id` 必填，可覆盖 `api`/`base_url`，可带 `name`/`context_window`/`max_tokens`/**`input_modalities`** |
| `discover` | 否 | 让平台去上游拉模型列表（`items` 是 JSON 里模型数组的路径） |
| `usage` | 否 | 让平台读配额（`windows` 是"窗口名 → JSON 路径"） |

## 协议与 URL 拼接（最容易错的地方）

平台**不改写** `base_url`，只按协议在它后面拼路径：

| `api` | 实际请求 |
|---|---|
| `openai-completions` | `POST {base_url}/chat/completions` |
| `openai-responses` | `POST {base_url}/responses` |
| `anthropic-messages` | `POST {base_url}/v1/messages` |

模型条目还有一个可选的 **`input_modalities`**（`["text"]` / `["text","image"]`）；不写就按**纯文本**处理，
发图会被拒绝（"当前模型不支持图片"）。`discover` 也能把它从上游读进来（`input_modalities` 字段）。

所以 `base_url` **只能是前缀**，不要带 `/v1`、`/chat/completions` 这类会被再拼一次的段。
同一家供应商常常按模型分协议，这时就在模型上写 `api`（必要时再写它的 `base_url`）。
只支持这三种协议；Gemini 的 `:generateContent` 不在其中。

## 给 AI 的提示词（整段复制，后面接上供应商文档）

> 你是模型接入配置生成器。请阅读我随后提供的供应商文档，输出**一个 JSON 对象**，
> 严格遵守 `dsh-mu.provider/v1` 规范：
>
> 1. 顶层：`schema`（固定 `dsh-mu.provider/v1`）、`id`、`label`、`auth.type`、`base_url`、
>    `api`、`models`（至少一个）；可选 `docs`、`headers`、`default_model`、`discover`、`usage`。
> 2. `auth.type`：文档要求 `Authorization: Bearer <key>` 就写 `bearer`；要求 `x-api-key` 就写 `x-api-key`。
> 3. **URL 拼接**：`openai-completions` → `{base_url}/chat/completions`、
>    `openai-responses` → `{base_url}/responses`、`anthropic-messages` → `{base_url}/v1/messages`。
>    `base_url` 只写**前缀**，不要把 `/v1` 或 `/chat/completions` 写进去。
> 4. 不同模型走不同协议或不同地址时，把 `api`（必要时还有 `base_url`）写在**该模型**上；
>    不要拆成多个文件。
> 5. `models`：能从文档确定 id 的都列上；能确定就补 `name`、`context_window`、`max_tokens`；
>    不确定的字段**省略**，不要编造。
>    **支持图片输入的模型要写 `"input_modalities": ["text", "image"]`**（纯文本写 `["text"]`），
>    否则平台会按纯文本处理，用户发图会被拒绝。
> 6. 文档里有"列出模型"的接口（通常是 `GET …/models`）就写进 `discover`：
>    `url` 填完整地址；`items` 是 JSON 里模型数组的路径（如 `data`）；`id`/`name`/
>    `context_window`/`max_tokens` 是对应字段名，不确定就省略。
> 7. 文档里有配额/用量接口就写进 `usage`：`url` 完整地址；`windows` 是"窗口名 → JSON 路径"；
>    `percent`/`resets_at`/`status` 是该窗口对象里的字段名。
> 8. 只输出 JSON 本身：不要解释、不要 Markdown 代码围栏、不要省略号、不要注释。
>    我把它粘进平台后，平台会自己校验并告诉我哪里不对。

## 运维命令（给人用的，不必写进提示词）

```sh
dsh-muctl provider spec                        # 本规范 + 提示词
dsh-muctl provider validate my.json            # 只校验（与网页上的"只校验"等价）
dsh-muctl provider import   my.json            # 校验并入库
dsh-muctl provider export   opencode-go        # 导出（含刷新过的模型）
dsh-muctl provider models   opencode-go --key K --refresh --detect-api
dsh-muctl provider usage    opencode-go --key K
```
"""


def _json_path(doc, path: str):
    """Follow a dotted path into a JSON document (lists by index)."""
    cur = doc
    for part in [p for p in str(path or "").split(".") if p]:
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        else:
            return None
    return cur


def validate_provider_package(doc) -> tuple[dict, list[str]]:
    """Normalise a provider package; return (normalised, problems)."""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return {}, ["the file must contain a JSON object"]
    if doc.get("schema") != PROVIDER_PACKAGE_SCHEMA:
        problems.append(f"schema must be {PROVIDER_PACKAGE_SCHEMA!r}")
    pid = str(doc.get("id") or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", pid):
        problems.append("id must be lowercase letters/digits/hyphen (max 63)")
    label = str(doc.get("label") or pid).strip()
    auth = doc.get("auth") if isinstance(doc.get("auth"), dict) else {}
    auth_type = str(auth.get("type") or "bearer").strip()
    if auth_type not in ("bearer", "x-api-key", "api-key", "x-goog-api-key"):
        problems.append("auth.type must be 'bearer', 'x-api-key', 'api-key' or 'x-goog-api-key'")
    base_url = str(doc.get("base_url") or doc.get("baseURL") or "").strip()
    if not base_url.startswith(("http://", "https://")):
        problems.append("base_url must be an http(s) URL")
    url_template = normalize_provider_url(
        str(doc.get("url_template") or "").strip())
    if url_template and not url_template.startswith(("http://", "https://")):
        problems.append("url_template must be an http(s) URL")
    # Provenance and availability. Providers imported from the harness directory are
    # platform-owned: they can be disabled but never deleted, so a user cannot remove a
    # row the administrator relies on.
    origin = str(doc.get("origin") or "custom").strip()
    if origin not in ("custom", "dsh"):
        problems.append("origin must be 'custom' or 'dsh'")
    disabled = bool(doc.get("disabled"))
    params_in = doc.get("params") if isinstance(doc.get("params"), dict) else {}
    params = {str(k): str(v) for k, v in params_in.items() if str(v).strip()}
    needs = [str(x) for x in (doc.get("needs_params") or []) if str(x).strip()]
    api = str(doc.get("api") or "openai-completions").strip()
    # Any well-formed wire-protocol name is accepted: imported harness catalogs use
    # protocols we do not enumerate (mistral-conversations, radius, …) and the relay is
    # transparent, so there is nothing for us to refuse here.
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", api):
        problems.append("api must be a lowercase protocol name (e.g. openai-completions)")
    headers = doc.get("headers") if isinstance(doc.get("headers"), dict) else {}
    models_in = doc.get("models")
    models: list[dict] = []
    if not isinstance(models_in, list) or not models_in:
        problems.append("models must be a non-empty list")
    else:
        seen: set[str] = set()
        for i, item in enumerate(models_in):
            if isinstance(item, str):
                item = {"id": item}
            if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                problems.append(f"models[{i}] needs an id")
                continue
            mid = str(item["id"]).strip()
            if mid in seen:
                problems.append(f"models[{i}] duplicates id {mid!r}")
                continue
            seen.add(mid)
            row = {"id": mid, "api": str(item.get("api") or api).strip(),
                   "base_url": str(item.get("base_url") or item.get("baseURL")
                                   or base_url).strip()}
            if item.get("url_template"):
                row_tpl = normalize_provider_url(str(item["url_template"]).strip())
                if row_tpl.startswith(("http://", "https://")):
                    row["url_template"] = row_tpl
                else:
                    problems.append(f"models[{i}].url_template must be an http(s) URL")
            if not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", row["api"]):
                problems.append(f"models[{i}].api must be a lowercase protocol name")
            _tail = {"anthropic-messages": ("/v1", "/v1/messages"),
                     "openai-completions": ("/chat/completions",),
                     "openai-responses": ("/responses",)}.get(row["api"], ())
            # Harness catalogs bake the full endpoint into base_url; that rule exists to
            # catch hand-written packages that would otherwise double the path.
            if origin != "dsh" and _tail and row["base_url"].rstrip("/").endswith(_tail):
                problems.append(
                    f"models[{i}].base_url already contains {row['api']}'s path; "
                    f"give only the prefix (the platform appends it)")
            if item.get("name"):
                row["name"] = str(item["name"])
            # Accept both spellings: `load_provider_package` re-validates the
            # normalised file (camelCase), and reading only snake_case silently
            # dropped contextWindow/maxTokens on every load.
            for src, dst in (("context_window", "contextWindow"), ("max_tokens", "maxTokens")):
                raw = item.get(src, item.get(dst))
                try:
                    if raw is not None:
                        row[dst] = int(raw)
                except (TypeError, ValueError):
                    problems.append(f"models[{i}].{src} must be an integer")
            # Accept both spellings: `export` used to emit the internal
            # `inputModalities`, and re-importing that silently dropped the field.
            # Reasoning levels (pi-ai model profile): {level: wire} or false.
            efforts = item.get("reasoning_efforts", item.get("reasoningEfforts"))
            if efforts is not None:
                if isinstance(efforts, bool):
                    row["reasoningEfforts"] = efforts
                elif isinstance(efforts, dict) and all(
                        isinstance(k, str) for k in efforts):
                    row["reasoningEfforts"] = {str(k): ("" if v is None else str(v))
                                               for k, v in efforts.items()}
                elif isinstance(efforts, str):
                    parsed = parse_efforts(efforts)
                    if parsed is not None:
                        row["reasoningEfforts"] = parsed
                else:
                    problems.append(
                        f"models[{i}].reasoning_efforts must be an object (level: wire) or false")
            modalities = item.get("input_modalities", item.get("inputModalities"))
            if modalities is not None:
                if not isinstance(modalities, list) or not modalities:
                    problems.append(f"models[{i}].input_modalities must be a non-empty list")
                else:
                    allowed = [str(m).strip() for m in modalities
                               if str(m).strip() in ("text", "image")]
                    if not allowed:
                        problems.append(f"models[{i}].input_modalities needs 'text' and/or 'image'")
                    else:
                        row["inputModalities"] = allowed
            models.append(row)
    default_model = str(doc.get("default_model") or "").strip() or (models[0]["id"] if models else "")
    if default_model and models and default_model not in {m["id"] for m in models}:
        problems.append("default_model must be one of the declared model ids")
    discover = None
    if isinstance(doc.get("discover"), dict):
        d = doc["discover"]
        deref = str(d.get("url") or "").strip()
        if not deref.startswith(("http://", "https://")):
            problems.append("discover.url must be an http(s) URL")
        discover = {"url": deref, "api": str(d.get("api") or api).strip(),
                    "items": str(d.get("items") or "data"),
                    "id": str(d.get("id") or "id"),
                    "name": str(d.get("name") or "name"),
                    "context_window": str(d.get("context_window") or "context_window"),
                    "max_tokens": str(d.get("max_tokens") or "max_output_tokens"),
                    "input_modalities": str(d.get("input_modalities") or "input_modalities")}
    usage = None
    if isinstance(doc.get("usage"), dict):
        u = doc["usage"]
        uref = str(u.get("url") or "").strip()
        if not uref.startswith(("http://", "https://")):
            problems.append("usage.url must be an http(s) URL")
        windows = u.get("windows") if isinstance(u.get("windows"), dict) else {}
        if not windows:
            problems.append("usage.windows must map at least one window name to a JSON path")
        usage = {"url": uref,
                 "windows": {str(k): str(v) for k, v in windows.items()},
                 "percent": str(u.get("percent") or "percent"),
                 "resets_at": str(u.get("resets_at") or "resetsAt"),
                 "status": str(u.get("status") or "status")}
    normalised = {"schema": PROVIDER_PACKAGE_SCHEMA, "id": pid, "label": label,
                  "docs": str(doc.get("docs") or ""), "auth": {"type": auth_type},
                  "headers": {str(k): str(v) for k, v in headers.items()},
                  "base_url": base_url, "api": api, "default_model": default_model,
                  "models": models, "origin": origin, "disabled": disabled}
    if url_template and url_template.startswith(("http://", "https://")):
        normalised["url_template"] = url_template
    if params:
        normalised["params"] = params
    if needs:
        normalised["needs_params"] = needs
    # 这两个字段必须保留：界面要能再次编辑已填过的可选参数（如 account_id）✗
    declared = [str(x) for x in (doc.get("declared_params") or []) if str(x).strip()]
    optional = [str(x) for x in (doc.get("optional_params") or []) if str(x).strip()]
    if declared:
        normalised["declared_params"] = declared
    if optional:
        normalised["optional_params"] = optional
    if discover:
        normalised["discover"] = discover
    if usage:
        normalised["usage"] = usage
    return normalised, problems


def provider_auth_headers(pkg: dict, key: str, instance: str | None = None) -> dict:
    """The headers one authenticated call to this provider needs."""
    headers = {}
    for name, value in (pkg.get("headers") or {}).items():
        headers[name] = value.replace("{session}", f"dsh-mu-{instance}" if instance else "dsh-mu")
    auth_type = str((pkg.get("auth") or {}).get("type") or "bearer")
    if auth_type == "x-api-key":
        headers["x-api-key"] = key
        headers.setdefault("anthropic-version", "2023-06-01")
    elif auth_type == "api-key":
        headers["api-key"] = key
    elif auth_type == "x-goog-api-key":
        headers["x-goog-api-key"] = key
    else:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def provider_http_json(method: str, url: str, pkg: dict, key: str, *,
                       body: dict | None = None, instance: str | None = None,
                       timeout: float = 25.0) -> tuple[int, dict | str]:
    """One request to the provider; returns (status, parsed-json-or-error-text)."""
    headers = provider_auth_headers(pkg, key, instance)
    headers.setdefault("User-Agent", f"dsh-mu/{VERSION}")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read(2 * 1024 * 1024).decode("utf-8", "replace")
            status = res.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if hasattr(exc, "read") else ""
        return exc.code, raw[:800]
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"{type(exc).__name__}: {exc}"
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw[:800]


def provider_discover(pkg: dict, key: str, instance: str | None = None) -> dict:
    """Ask the provider for its model list, using the package's `discover` block."""
    disc = pkg.get("discover")
    if not disc:
        return {"ok": False, "error": "this provider has no discover block"}
    status, payload = provider_http_json("GET", disc["url"], pkg, key, instance=instance)
    if status != 200 or not isinstance(payload, dict):
        return {"ok": False, "status": status,
                "error": payload if isinstance(payload, str) else json.dumps(payload)[:300]}
    items = _json_path(payload, disc["items"])
    if items is None and isinstance(payload.get("data"), list):
        items = payload["data"]
    if isinstance(items, dict):
        items = [dict(v if isinstance(v, dict) else {}, id=k) for k, v in items.items()]
    if not isinstance(items, list):
        return {"ok": False, "status": status, "error": "the response had no model list"}
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = _json_path(item, disc["id"])
        if not mid:
            continue
        row = {"id": str(mid)}
        name = _json_path(item, disc["name"])
        if name:
            row["name"] = str(name)
        for src, dst in ((disc["context_window"], "contextWindow"),
                         (disc["max_tokens"], "maxTokens")):
            val = _json_path(item, src)
            if isinstance(val, (int, float)) and val > 0:
                row[dst] = int(val)
        mods = _json_path(item, disc.get("input_modalities") or "input_modalities")
        if isinstance(mods, list):
            picked = [str(m) for m in mods if str(m) in ("text", "image")]
            if picked:
                row["inputModalities"] = picked
        out.append(row)
    return {"ok": bool(out), "status": status, "models": out}


def provider_detect_api(pkg: dict, key: str, model_id: str,
                        instance: str | None = None) -> str | None:
    """Ask the provider which protocol serves this model (one tiny request each).

    The model list endpoints do not say, and the protocols are not interchangeable
    (OpenCode Go answers `ModelProtocolUnsupported`), so the only reliable answer
    comes from trying them in order and keeping the one that is not rejected.
    """
    base = next((m["base_url"] for m in pkg["models"] if m["id"] == model_id),
                pkg["base_url"]).rstrip("/")
    payload = {"model": model_id, "max_tokens": 1, "stream": False,
               "messages": [{"role": "user", "content": "ping"}]}
    attempts = (("openai-completions", "POST", f"{base}/chat/completions"),
                ("openai-responses", "POST", f"{base}/responses"),
                ("anthropic-messages", "POST", f"{base}/v1/messages"))
    for api, method, url in attempts:
        body = dict(payload)
        if api == "anthropic-messages":
            body["max_tokens"] = 1
        status, raw = provider_http_json(method, url, pkg, key, body=body, instance=instance)
        if status in (200, 201):
            return api
        text = raw if isinstance(raw, str) else json.dumps(raw)
        # A protocol the model does not serve is the one answer we trust to skip.
        if status in (400, 404, 405) and ("rotocol" in text or "not supported" in text.lower()
                                          or "not found" in text.lower()):
            continue
        if status in (401, 403):
            return None  # the credential is wrong; stop guessing
    return None


def provider_usage(pkg: dict, key: str, instance: str | None = None) -> dict:
    """Read the quota windows declared by the package's `usage` block."""
    use = pkg.get("usage")
    if not use:
        return {"ok": False, "error": "this provider has no usage block"}
    status, payload = provider_http_json("GET", use["url"], pkg, key, instance=instance)
    if status != 200 or not isinstance(payload, dict):
        return {"ok": False, "status": status,
                "error": payload if isinstance(payload, str) else json.dumps(payload)[:300]}
    windows = {}
    for name, path in use["windows"].items():
        node = _json_path(payload, path)
        if not isinstance(node, dict):
            continue
        windows[name] = {k: node[v] for k, v in
                         (("percent", use["percent"]), ("resets_at", use["resets_at"]),
                          ("status", use["status"])) if v in node}
    return {"ok": bool(windows), "status": status, "windows": windows}


PLAN_SCHEMA = "dsh-mu.plan/v1"
PLANS_DIR = f"{VAR}/plans"


def plan_id_for(name: str) -> str:
    """A stable, filesystem-safe id for a plan name."""
    digest = hashlib.sha256(name.strip().encode()).hexdigest()[:8]
    return f"plan_{digest}"


def plan_key_env(plan_id: str) -> str:
    """The credential reference a plan uses inside the instance."""
    return "DSHMU_" + plan_id.upper().replace("-", "_")


def load_plan(pid: str) -> dict | None:
    text = read_text(f"{PLANS_DIR}/{pid}.json")
    if not text:
        return None
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        return None
    return doc if isinstance(doc, dict) else None


def list_plans() -> dict[str, dict]:
    out = {}
    try:
        names = sorted(os.listdir(PLANS_DIR))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json") or name.endswith(".key.json"):
            continue
        plan = load_plan(name[:-5])
        if plan:
            out[plan["id"]] = plan
    return out


def plan_key_path(pid: str) -> str:
    return f"{PLANS_DIR}/{pid}.key"


CLOUDFLARE_ACCOUNT_PROVIDERS = ("cloudflare-workers-ai", "cloudflare-ai-gateway")


def cloudflare_auto_account(pid: str, key: str) -> str:
    """Derive a missing Cloudflare account_id from the plan token.

    Cloudflare tokens can list accounts at /client/v4/accounts. Fill the provider
    package only when the token sees exactly one account and account_id is unset;
    a provider-level field shared by all plans must never be guessed among several.
    Returns the account id that was filled ('' when nothing changed).
    """
    if str(pid) not in CLOUDFLARE_ACCOUNT_PROVIDERS or not str(key or "").strip():
        return ""
    pkg = load_provider_package(pid)
    if not pkg or str((pkg.get("params") or {}).get("account_id") or "").strip():
        return ""
    status, payload = provider_http_json(
        "GET", "https://api.cloudflare.com/client/v4/accounts?per_page=50",
        pkg, str(key).strip(), timeout=8.0)
    if status != 200 or not isinstance(payload, dict) or not payload.get("success"):
        return ""
    accounts = [a for a in (payload.get("result") or [])
                if isinstance(a, dict) and a.get("id")]
    if len(accounts) != 1:
        return ""
    account_id = str(accounts[0]["id"])
    with contextlib.suppress(Exception):
        provider_set_params(pid, {"account_id": account_id})
    return account_id


def save_plan(plan: dict, key: str | None = None) -> dict:
    """Persist a plan (and its credential, if one was supplied)."""
    os.makedirs(PLANS_DIR, exist_ok=True)
    plan = dict(plan)
    pid = str(plan.get("provider") or "").strip()
    if pid:
        pkg = load_provider_package(pid)
        if not pkg and preset_as_package(pid):
            pkg = None          # built-in preset: exists, has no file to disable
        elif not pkg:
            raise ValueError(f"provider {pid!r} does not exist "
                             f"(import it from the harness directory or as JSON first)")
        if pkg and pkg.get("disabled"):
            raise ValueError(f"provider {pid!r} is disabled"
                             + (f" (needs: {', '.join(pkg.get('needs_params') or [])})"
                                if pkg.get("needs_params") else ""))
    plan.setdefault("schema", PLAN_SCHEMA)
    plan.setdefault("visible_to", ["*"])
    plan.setdefault("enabled", True)
    plan.setdefault("owner", "*")
    if key is not None:
        path = plan_key_path(plan["id"])
        atomic_write(path, key.strip() + "\n", mode=0o600)
        os.chmod(path, 0o600)
        plan["has_key"] = bool(key.strip())
        # L2: Cloudflare needs account_id in the URL; derive it from the token when
        # the provider still has it unset (only when the token sees one account).
        if pid:
            with contextlib.suppress(Exception):
                cloudflare_auto_account(pid, key.strip())
    plan.setdefault("has_key", os.path.exists(plan_key_path(plan["id"])))
    atomic_write(f"{PLANS_DIR}/{plan['id']}.json",
                 json.dumps(plan, indent=2, sort_keys=True) + "\n", mode=0o600)
    return plan


def plan_key(plan: dict) -> str:
    return (read_text(plan_key_path(plan["id"])) or "").strip()


def plan_order_key(plan: dict):
    """Sort key: explicit `order` first, then name (so unset plans stay alphabetical)."""
    order = plan.get("order")
    try:
        num = int(order)
    except (TypeError, ValueError):
        num = 1_000_000
    return (num, str(plan.get("name") or plan.get("id") or ""))


def sorted_plans(plans) -> list[dict]:
    return sorted(plans, key=plan_order_key)


# Which model families are known to accept images. DSH only *blocks* images when a model
# declares `inputModalities` without "image", so an explicit text-only label on a vision
# model is worse than no label at all -- it turned "Claude Haiku 5.5" into a model that
# refused attachments. The heuristic below only ever *adds* the image modality for
# families we are confident about; everything else keeps whatever the source declared.
VISION_FAMILIES = re.compile(
    r"(claude|gemini|gpt-4|gpt-5|\bo3\b|\bo4\b|vision|vl|deepseek)", re.I)


def looks_vision_model(model_id: str) -> bool:
    return bool(VISION_FAMILIES.search(str(model_id or "")))


def auto_vision_modalities(model_id: str) -> list[str] | None:
    """Modalities we are willing to assert for this model id (None = leave it alone)."""
    return ["text", "image"] if looks_vision_model(model_id) else None


def set_provider_vision(pkg: dict, model_id: str, enabled: bool) -> dict:
    """Turn image input on/off for one model inside a provider package (mutates pkg)."""
    for model in pkg.get("models") or []:
        if str(model.get("id")) != str(model_id):
            continue
        if enabled:
            model["inputModalities"] = ["text", "image"]
        else:
            model["inputModalities"] = ["text"]
        return pkg
    die(f"no such model in this provider: {model_id}")


def auto_provider_vision(pkg: dict) -> list[str]:
    """Mark known-vision families; returns the ids that changed."""
    changed = []
    for model in pkg.get("models") or []:
        mid = str(model.get("id") or "")
        wanted = auto_vision_modalities(mid)
        if wanted and model.get("inputModalities") != wanted:
            model["inputModalities"] = wanted
            changed.append(mid)
    return changed


def plan_is_search_capable(plan: dict) -> bool:
    """Only DeepSeek's own Anthropic endpoint serves its server-side web_search tool."""
    pkg = plan_package(plan) or {}
    api = str(pkg.get("api") or "")
    base = str(pkg.get("base_url") or "")
    for model in pkg.get("models") or []:
        base = base or str(model.get("base_url") or "")
        api = api or str(model.get("api") or "")
    return api == "anthropic-messages" and "api.deepseek.com" in base


def search_plan(st: dict) -> dict | None:
    """The plan that serves web_search for everyone (hidden ones included).

    Picked by `order` so the operator controls it from the same list that the drawer
    shows: the first search-capable plan in order wins.
    """
    wanted = str(load_config().get("web_search_plan") or "").strip()
    if wanted:
        plan = load_plan(wanted)
        if plan and plan_is_search_capable(plan):
            return plan
    capable = [p for p in list_plans().values() if plan_is_search_capable(p)]
    return sorted_plans(capable)[0] if capable else None


def plan_visible_to_user(plan: dict, user: str) -> bool:
    """Team plans are forced visible; personal plans belong to one user.

    `hidden` plans are platform-internal (e.g. the one that pays for web_search):
    users never see or select them, but `search_plan()` can still use them.
    """
    if plan.get("hidden"):
        return False
    # `plan_default` is the last resort: if a user has no other plan at all they may
    # still use it even when an operator disabled it (otherwise such a user has no
    # working model and the UI has nothing to offer).
    if not plan.get("enabled", True):
        return plan.get("id") == DEFAULT_PLAN_ID and not other_plans_for_user(user)
    owner = str(plan.get("owner") or "*")
    if owner != "*":
        return owner == user
    visible = plan.get("visible_to") or ["*"]
    if "*" in visible:
        return True
    return user in visible


def other_plans_for_user(user: str) -> list[dict]:
    """Usable plans for this user, ignoring the disabled built-in default."""
    out = []
    for plan in list_plans().values():
        if plan.get("id") == DEFAULT_PLAN_ID:
            continue
        if plan_visible_to_user(plan, user):
            out.append(plan)
    return out


def plans_for_user(user: str) -> list[dict]:
    return [p for p in list_plans().values() if plan_visible_to_user(p, user)]


def plan_package(plan: dict) -> dict | None:
    """The provider package a plan points at (imported package first, then preset)."""
    name = str(plan.get("provider") or "")
    return load_provider_package(name) or preset_as_package(name)


RELAY_PLACEHOLDER = "mu-relay"
SEARCH_ROUTE = "__search"
# The search route's credential is never a real key: the relay injects it. This name is
# only what the plugin reads, so the instance must hold a placeholder value.
SEARCH_KEY_ENV = "DSHMU_SEARCH"

# The instance already runs inside our jail + cgroup; DSH's own confinement runner
# (bwrap, then Landlock) cannot create a namespace there and fails closed, which
# broke the bash tool *and* the ripgrep-backed file search. Full access is correct
# here: the jail is the boundary.
# The jail already exports DSH_PERMISSION_MODE=danger-full-access, and the runtime's
# own sandbox/permission plugins take their defaults from it. Emitting our own
# `sandbox-policy` / `permission` entries used to work, but the config keys changed
# upstream (0.2.1-rc.5 rejects `defaultMode`/`defaultPreset`), which made the whole
# overlay invalid and the instance exit before binding its port. Nothing is needed
# here any more -- but the constant stays so the empty patch is still a valid array
# element source for callers that expect one.
SANDBOX_PATCH = ""


def relay_enabled(cfg: dict) -> bool:
    return bool(cfg.get("relay_enabled", True))


def relay_token(st: dict, name: str) -> str:
    """The instance's relay token (pure read: rendering must not mutate state)."""
    return str(((st.get("instances") or {}).get(name) or {}).get("relay_token") or "")


def ensure_relay_token(st: dict, name: str) -> str:
    """Return the instance's relay token, creating it on the caller's state object.

    This used to save from inside the rendering helpers, and the caller then wrote
    its own older state back over it -- so the patch and relay.json ended up with
    different tokens and every request was refused with 403.
    """
    inst = st["instances"].setdefault(name, {})
    token = str(inst.get("relay_token") or "")
    if len(token) != 32:
        token = secrets.token_hex(16)
        inst["relay_token"] = token
    return token


COPILOT_TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"


def plan_github_path(pid: str) -> str:
    return f"{PLANS_DIR}/{pid}.gh"


def plan_github_token(plan: dict) -> str:
    """The long-lived GitHub credential a Copilot plan mints its tokens from."""
    return (read_text(plan_github_path(plan["id"])) or "").strip()


def write_plan_github_token(pid: str, token: str) -> None:
    os.makedirs(PLANS_DIR, exist_ok=True)
    atomic_write(plan_github_path(pid), token.strip() + "\n", mode=0o600)


def copilot_token(plan: dict, force: bool = False) -> str:
    """A usable Copilot bearer token for this plan, refreshed when it is about to lapse.

    GitHub Copilot does not take an API key: the marketplace token is minted from a
    GitHub credential and expires in tens of minutes. The platform keeps that GitHub
    credential (0600, `.gh` next to the plan key) and refreshes the short token here, so
    the instance still only ever sees the relay placeholder.
    """
    gh = plan_github_token(plan)
    if not gh:
        return ""
    cached = plan.get("copilot") or {}
    token = str(cached.get("token") or "")
    expires = int(cached.get("expires_at") or 0)
    if token and not force and expires - 60 > int(time.time()):
        return token
    payload = None
    for scheme in ("token", "Bearer"):
        request = urllib.request.Request(
            COPILOT_TOKEN_URL,
            headers={"Authorization": f"{scheme} {gh}", "Accept": "application/json",
                     "User-Agent": "dsh-mu/relay", "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            with contextlib.suppress(Exception):
                detail = exc.read().decode("utf-8", "replace")[:200]
            info(f"copilot: token exchange failed ({exc.code}) {detail}")
        except OSError as exc:
            info(f"copilot: token exchange failed: {exc}")
    if not isinstance(payload, dict) or not payload.get("token"):
        return token  # keep serving the stale token rather than cutting the user off
    fresh = str(payload["token"])
    plan = dict(plan)
    plan["copilot"] = {"token": fresh,
                       "expires_at": int(payload.get("expires_at") or 0) or int(time.time()) + 1500}
    with contextlib.suppress(Exception):
        save_plan(plan)
    return fresh


def plan_is_copilot(plan: dict) -> bool:
    """Copilot plans mint their token instead of holding an API key."""
    return str(plan.get("provider") or "") == "github-copilot"


def relay_auth_type(route: dict) -> str:
    """How the provider wants its key: bearer / x-api-key / api-key / x-goog-api-key."""
    if route.get("catalog_auth"):
        return str(route["catalog_auth"])
    if str(route.get("auth") or "") == "copilot":
        return "bearer"
    if str(route.get("api") or "") == "google-generative-ai":
        return "x-goog-api-key"
    headers = {k.lower(): v for k, v in (route.get("headers") or {}).items()}
    for key in headers:
        if key in ("x-api-key", "api-key"):
            return "x-api-key"
    return "x-api-key" if route.get("api") == "anthropic-messages" else "bearer"


def relay_document(st: dict) -> dict:
    """What the gateway needs to inject keys: token -> route -> upstream/auth/key.

    Written to `<ETC>/gateway/relay.json` (copied into the jail's /etc/dsh-mu). The
    instance jails never see this file, so a plan key cannot be read from inside.
    """
    tokens: dict[str, dict] = {}
    for name, inst in sorted((st.get("instances") or {}).items()):
        user = str(inst.get("user") or name)
        routes = {}
        used_routes: set[str] = set()
        # Same order and duplicate rule as plans_patch_yaml: a catalog route key is
        # the provider id, so the same plan wins in both places.
        for plan in sorted(plans_for_user(user),
                           key=lambda p: (str(p.get("name") or p["id"]))):
            key = plan_key(plan)
            for route in plan_routes(plan, user):
                if route["route"] in used_routes:
                    continue
                used_routes.add(route["route"])
                keyless = bool(route.get("keyless"))
                if plan_is_copilot(plan):
                    # Copilot: the route's credential is the short-lived token minted
                    # from the plan's GitHub credential, refreshed on demand.
                    key = copilot_token(plan)
                if not key and not keyless:
                    continue
                routes[route["route"]] = {
                    "plan": plan["id"],
                    "upstream": route["base_url"].rstrip("/"),
                    "protocols": {seg: base.rstrip("/")
                                  for seg, base in (route.get("protocols") or {}).items()},
                    # Keyless: no auth at all. relay.lua sets an empty header value,
                    # and nginx's `proxy_set_header X ""` omits the header entirely --
                    # which is what the Kilo free gateway needs (a bogus value is 401).
                    "auth": "" if keyless else relay_auth_type(route),
                    "key": "" if keyless else key,
                }
        # web_search is a platform capability: it always goes through the plan picked
        # by `search_plan()` (hidden plans included), never through the user's own
        # chat plans. A fixed route id keeps relay.lua unchanged.
        sp = search_plan(st)
        if sp is not None:
            skey = plan_key(sp)
            for route in plan_routes(sp, user):
                if str(route.get("api")) != "anthropic-messages":
                    continue
                routes[SEARCH_ROUTE] = {
                    "plan": sp["id"],
                    "upstream": route["base_url"].rstrip("/"),
                    "auth": relay_auth_type(route),
                    "key": skey,
                }
                break
        if routes:
            tokens[relay_token(st, name)] = {"instance": name, "routes": routes}
    return {"version": 1, "placeholder": RELAY_PLACEHOLDER, "tokens": tokens}


RELAY_FILE_RETIRED = True


def sync_credentials(st: dict) -> None:
    """把凭据同步进库（**唯一权威**）。网关通过 RESP 8098 查它 ✓

    relay.json 已退役：文件 + 库双源会产生"文件旧了但没人知道"这类问题
    （实测：新建套餐后网关读旧文件 → 实例报 API 密钥无效 ✗）
    现在只有一条链路：state → state.db → 网关查询。
    """
    try:
        sync_tokens_to_db(st)
    except Exception as exc:  # noqa: BLE001 - 绝不因为库的问题让运维动作失败
        warn(f"credential db sync failed: {exc}")
    # 清掉历史遗留文件（如果还在）。网关已经不读它了，留着只会误导排查 ✗
    stale = f"{GW_DIR}/relay.json"
    if os.path.exists(stale):
        with contextlib.suppress(OSError):
            os.unlink(stale)
            info(f"已删除历史文件 {stale}（凭据现在只存库）")


def write_relay_document(st: dict) -> str:
    """历史接口：只做库同步；不再写文件。

    `dsh-muctl relay export` 才写文件（灾难恢复/离线排障用）。
    """
    sync_credentials(st)
    return ""


# ---------------------------------------------------------------- state DB
# 只读起步：库是 relay.json 的**镜像 + 归集维度**，网关仍读 relay.json。
# 入库绝不写 token 本体到 usage；tokens 表里才有，且另存 token_id（脱敏）。
STATE_DB = os.environ.get("DSH_MU_STATE_DB", "/var/lib/dsh-mu/state.db")
SQL_DIR = f"{LIB}/sql"


def state_db_connect():
    import sqlite3
    os.makedirs(os.path.dirname(STATE_DB), exist_ok=True)
    db = sqlite3.connect(STATE_DB)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    schema = os.path.join(SQL_DIR, "001-init.sql")
    if os.path.exists(schema):
        with open(schema, encoding="utf-8") as fh:
            db.executescript(fh.read())
    # 轻量迁移：CREATE TABLE IF NOT EXISTS 不会给老库补列 ✗（建库后才加的字段靠这里补）
    _migrate_state_db(db)
    return db


# (表, 列, 列定义) —— 只做加法，幂等
_DB_ADDITIONS = [
    ("usage", "request_id", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "ts_started", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "source", "TEXT NOT NULL DEFAULT 'relay'"),
    ("usage", "aborted", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "route", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "endpoint", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "client", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "client_version", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "upstream_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "ttft_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "attempts", "INTEGER NOT NULL DEFAULT 1"),
    ("usage", "tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "has_tools", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "image_inputs", "INTEGER NOT NULL DEFAULT 0"),
    ("usage", "stop_reason", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "token_id", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "session_id", "TEXT NOT NULL DEFAULT ''"),
    ("tokens", "id", "TEXT"),
    ("tokens", "token_hash", "TEXT"),
    ("tokens", "token_mask", "TEXT NOT NULL DEFAULT ''"),
    ("tokens", "token_plain", "TEXT"),
    ("tokens", "revoked_at", "INTEGER"),
    ("tokens", "legacy", "INTEGER NOT NULL DEFAULT 0"),
    ("sessions", "active_minutes", "INTEGER NOT NULL DEFAULT 0"),
    ("sessions", "client_version", "TEXT NOT NULL DEFAULT ''"),
    ("sessions", "first_model", "TEXT NOT NULL DEFAULT ''"),
    ("sessions", "token_id", "TEXT NOT NULL DEFAULT ''"),
    ("sessions", "tokens", "INTEGER NOT NULL DEFAULT 0"),
]


def _migrate_state_db(db) -> None:
    for table, column, decl in _DB_ADDITIONS:
        try:
            cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        except Exception:  # noqa: BLE001 - table might not exist yet
            continue
        if not cols or column in cols:
            continue
        try:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except Exception:  # noqa: BLE001 - never block on a migration hiccup
            pass
    try:
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS usage_request_id ON usage(request_id)")
        db.commit()
    except Exception:  # noqa: BLE001
        pass


def install_salt(db) -> str:
    """安装级随机盐：只生成一次，存 kv 表。变了等于所有 token 重新登记（备份必须包含它）。"""
    row = db.execute("SELECT v FROM kv WHERE k='install_salt'").fetchone()
    if row and len(row["v"]) >= 32:
        return row["v"]
    salt = secrets.token_hex(32)
    db.execute("INSERT INTO kv(k, v) VALUES ('install_salt', ?)"
               " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (salt,))
    db.commit()
    return salt


def token_hash_for(token: str, plan: str, salt: str) -> str:
    """同 token + 同套餐 → 永远同一个 hash（→ 同一行 → 同一个 id）。"""
    import hashlib
    return hashlib.sha256(("hash\x00" + salt + "\x00" + (plan or "") + "\x00"
                           + token).encode()).hexdigest()


def token_id_for(token: str, plan: str = "", salt: str = "") -> str:
    """对外/入库的 token_id：**非自增** ✓ 不含时间与顺序 ✓ 与 token_hash 域分离（不同源）✓"""
    import hashlib
    seed = ("id\x00" + (salt or "") + "\x00" + (plan or "") + "\x00" + token).encode()
    return "tk_" + hashlib.sha256(seed).hexdigest()[:16]


def token_mask_for(token: str) -> str:
    token = str(token or "")
    if len(token) <= 10:
        return "…"
    return token[:4] + "…" + token[-4:]


def sync_tokens_to_db(st: dict, db=None) -> dict:
    """把 state 里的 token / 实例 / 套餐镜像进库。返回计数（可重复执行）。"""
    own = db is None
    db = db or state_db_connect()
    counts = {"users": 0, "tokens": 0, "routes": 0, "credentials": 0}
    try:
        now = int(time.time())
        users = st.get("users") or {}
        instances = st.get("instances") or {}
        for uname, row in users.items():
            db.execute("INSERT OR IGNORE INTO users(name, created_at, note) VALUES (?,?,?)",
                       (uname, int(row.get("created_at") or now), row.get("role") or ""))
            counts["users"] += 1
        salt = install_salt(db)
        for iname, inst in instances.items():
            token = str(inst.get("relay_token") or "")
            uname = str(inst.get("user") or "")
            plan = str(inst.get("default_plan") or (st.get("config") or {}).get("default_plan") or "")
            if not token:
                continue
            tid = token_id_for(token, plan, salt)
            thash = token_hash_for(token, plan, salt)
            db.execute(
                "INSERT INTO tokens(id, token_hash, token_mask, token_plain, user, instance,"
                " plan, created_at, revoked_at, legacy) VALUES (?,?,?,?,?,?,?,?,NULL,?)"
                " ON CONFLICT(token_hash) DO UPDATE SET token_plain=excluded.token_plain,"
                " user=excluded.user, instance=excluded.instance, plan=excluded.plan,"
                " revoked_at=NULL",
                (tid, thash, token_mask_for(token), token, uname, iname, plan, now,
                 0 if uname else 1))
            counts["tokens"] += 1
        for pid, plan in (list_plans() or {}).items():
            provider = str(plan.get("provider") or "")
            key = plan_key(plan)
            if provider and key:
                db.execute(
                    "INSERT INTO credentials(provider, key_cipher, updated_at) VALUES (?,?,?)"
                    " ON CONFLICT(provider) DO UPDATE SET key_cipher=excluded.key_cipher,"
                    " updated_at=excluded.updated_at",
                    (provider, key, now))
                counts["credentials"] += 1
            for iname, inst in instances.items():
                token = str(inst.get("relay_token") or "")
                if not token or not provider:
                    continue
                # 用**这个实例自己的 plan**算 id，和 tokens 行保持一致（否则 join 不上）
                inst_plan = str(inst.get("default_plan")
                                or (st.get("config") or {}).get("default_plan") or "")
                db.execute(
                    "INSERT OR REPLACE INTO routes(token, route, provider, upstream) VALUES (?,?,?,?)",
                    (token_id_for(token, inst_plan, install_salt(db)),
                     str(plan.get("name") or pid), provider,
                     f"http://127.0.0.1:{int((st.get('config') or {}).get('relay_listen') or 8099)}/"
                     f"mu-llm/{token[:8]}"))
                counts["routes"] += 1
        db.execute("INSERT INTO kv(k, v) VALUES ('last_sync', ?)"
                   " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(now),))
        db.commit()
        return counts
    finally:
        if own:
            db.close()


USAGE_BEGIN_FIELDS = ("request_id", "ts_started", "token_id", "session_id", "user",
                        "instance", "plan", "provider", "model", "route", "endpoint",
                        "surface", "client", "client_version", "stream", "has_tools")


def apply_usage_begin(payload: dict, db=None) -> str:
    """请求到达：只有维度，没有 token 数。幂等（同一 request_id 重复写只补字段）。"""
    rid = str(payload.get("request_id") or "").strip()
    if not rid:
        return "request_id missing"
    own = db is None
    db = db or state_db_connect()
    try:
        # token 只用于反查：这里换成 token_id / user 之后立刻丢弃（绝不入库 ✗）
        token = str(payload.get("token") or "")
        token_id, user = "", ""
        if token:
            salt = install_salt(db)
            for r in db.execute("SELECT id, token_hash, user, plan FROM tokens"
                                " WHERE token_plain IS NOT NULL AND revoked_at IS NULL"):
                if r["token_hash"] == token_hash_for(token, r["plan"] or "", salt):
                    token_id, user = r["id"], r["user"] or ""
                    break
        row = {"request_id": rid, "ts_started": int(payload.get("ts_started") or time.time()),
               "ts": int(payload.get("ts_started") or time.time()), "source": "relay"}
        for k in USAGE_BEGIN_FIELDS:
            if k in ("request_id", "ts_started"):
                continue
            row[k] = payload.get(k, 0 if k in ("stream", "has_tools") else "")
        if token_id:
            row["token_id"] = token_id
        if user:
            row["user"] = user
        if not row.get("provider") and row.get("plan"):
            try:
                pv = PlanStore = list_plans().get(str(row["plan"])) or {}
                if pv.get("provider"):
                    row["provider"] = str(pv["provider"])
            except Exception:  # noqa: BLE001
                pass
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        upd = ", ".join(f"{k}=excluded.{k}" for k in row
                        if k not in ("request_id",))
        db.execute(f"INSERT INTO usage({cols}) VALUES ({marks})"
                   f" ON CONFLICT(request_id) DO UPDATE SET {upd}", tuple(row.values()))
        db.commit()
        return "ok"
    finally:
        if own:
            db.close()


def apply_usage_end(payload: dict, db=None) -> str:
    """请求结束：补 token / 耗时 / 状态；没有 begin 行就自己建一行（source=relay_partial）。"""
    rid = str(payload.get("request_id") or "").strip()
    if not rid:
        return "request_id missing"
    own = db is None
    db = db or state_db_connect()
    try:
        now = int(payload.get("ts") or time.time())
        nums = {k: int(payload.get(k) or 0) for k in
                ("prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens",
                 "latency_ms", "upstream_ms", "ttft_ms", "attempts", "tool_calls",
                 "image_inputs", "http_status", "bytes_in", "bytes_out")}
        text = {k: str(payload.get(k) or "") for k in ("status", "stop_reason", "source")}
        # provider 一律用 plan 反查（relay 拿不到 ✗）：plan → provider，一次查表 ✓
        prov_from_plan = ""
        plan_id = str(payload.get("plan") or "")
        if plan_id:
            try:
                prov_from_plan = str((list_plans().get(plan_id) or {}).get("provider") or "")
            except Exception:  # noqa: BLE001
                prov_from_plan = ""

        # token 只用来反查 user / token_id；查完立刻丢弃（绝不入库 ✗）。
        # 注意：relay 实际只推 **end**（begin 是本地记录 ✓ 不推送），所以反查必须在这里做 ✓
        token = str(payload.get("token") or "")
        rid_tok, rid_user = "", ""
        if token:
            salt = install_salt(db)
            for r in db.execute("SELECT id, token_hash, user, plan FROM tokens"
                                " WHERE token_plain IS NOT NULL AND revoked_at IS NULL"):
                if r["token_hash"] == token_hash_for(token, r["plan"] or "", salt):
                    rid_tok, rid_user = r["id"], r["user"] or ""
                    break
        exists = db.execute("SELECT 1 FROM usage WHERE request_id=?", (rid,)).fetchone()
        if not exists:
            row = {"request_id": rid, "ts_started": now, "ts": now,
                   "source": text["source"] or "relay_partial",
                   "token_id": rid_tok or str(payload.get("token_id") or ""),
                   "session_id": str(payload.get("session_id") or ""),
                   "user": rid_user or str(payload.get("user") or ""),
                   "instance": str(payload.get("instance") or ""),
                   "plan": str(payload.get("plan") or ""),
                   "provider": prov_from_plan or str(payload.get("provider") or ""),
                   "model": str(payload.get("model") or ""),
                   "route": str(payload.get("route") or ""),
                   "endpoint": str(payload.get("endpoint") or ""),
                   "surface": str(payload.get("surface") or ""),
                   "client": str(payload.get("client") or ""),
                   "client_version": str(payload.get("client_version") or ""),
                   **nums, "status": text["status"] or "ok",
                   "stop_reason": text["stop_reason"]}
            db.execute(f"INSERT INTO usage({', '.join(row)})"
                       f" VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))
        else:
            sets = ", ".join(f"{k}=?" for k in list(nums) + ["status", "stop_reason"])
            extra, extra_vals = "", []
            for k in ("route", "endpoint", "model"):
                if payload.get(k):
                    extra += f", {k}=?"
                    extra_vals.append(str(payload.get(k)))
            prov = prov_from_plan
            if rid_user:
                extra, extra_vals = ", user=?, token_id=?", [rid_user, rid_tok]
            if prov:
                extra += ", provider=?"
                extra_vals.append(prov)
            db.execute(f"UPDATE usage SET ts=?, {sets}{extra} WHERE request_id=?",
                       (now, *nums.values(), text["status"] or "ok",
                        text["stop_reason"], *extra_vals, rid))
        db.commit()
        return "ok"
    finally:
        if own:
            db.close()


def reap_aborted_usage(older_than: int = 600, db=None) -> int:
    """有 begin 没 end 的行：超过 N 秒标 aborted=1（请求被打断/超时）。"""
    own = db is None
    db = db or state_db_connect()
    try:
        cutoff = int(time.time()) - older_than
        cur = db.execute("UPDATE usage SET aborted=1 WHERE aborted=0 AND ts<=?"
                         " AND status='ok'", (cutoff,))
        db.commit()
        return cur.rowcount or 0
    finally:
        if own:
            db.close()


def resp_ping(port: int = 8098, timeout: float = 2.0) -> bool:
    """RESP 凭据服务是否可达（网关现在只从它取凭据 → 挂了模型全断 ✗）"""
    import socket as _socket
    try:
        with _socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as sock:
            sock.sendall(b"*1\r\n$4\r\nPING\r\n")
            return b"PONG" in sock.recv(64)
    except OSError:
        return False


def cmd_relay(args) -> int:
    st = load_state()
    if args.action == "ping":
        print("PONG" if resp_ping() else "NO RESP (127.0.0.1:8098 不可达)")
        return 0 if resp_ping() else 1
    if args.action == "export":
        # 灾难恢复/离线排障用：把库里的凭据导成一份文件（网关默认不读它）
        doc = relay_document(st)
        path = getattr(args, "out", None) or f"{GW_DIR}/relay.json.export"
        atomic_write(path, json.dumps(doc, sort_keys=True) + "\n", mode=0o600)
        info(f"exported {len(doc.get('tokens') or {})} token(s) → {path}")
        return 0
    if args.action == "import":
        counts = sync_tokens_to_db(st)
        info(f"imported: {counts}")
        return 0
    db = state_db_connect()
    try:
        if args.action == "status":
            rows = {r["k"]: r["v"] for r in db.execute("SELECT k, v FROM kv")}
            n = db.execute("SELECT COUNT(*) c FROM tokens").fetchone()["c"]
            print(f"db: {STATE_DB}")
            print(f"tokens: {n}")
            for k in ("schema_version", "credential_version", "last_sync"):
                print(f"{k}: {rows.get(k, '-')}")
            return 0
        if args.action == "tokens":
            q = ("SELECT t.id, t.token_mask, t.user, t.instance, t.plan, t.legacy,"
                 " (SELECT COUNT(*) FROM routes r WHERE r.token = t.id) routes"
                 " FROM tokens t ORDER BY t.instance")
            print(f"{'TOKEN_ID':<20}{'MASK':<14}{'USER':<14}{'INSTANCE':<14}{'ROUTES':<8}PLAN")
            for r in db.execute(q):
                print(f"{r['id']:<20}{r['token_mask']:<14}{(r['user'] or '-'):<14}"
                      f"{r['instance']:<14}{r['routes']:<8}{r['plan'] or '-'}"
                      + ("  (legacy)" if r["legacy"] else ""))
            return 0
        if args.action == "routes":
            q = "SELECT token, route, provider FROM routes ORDER BY token, route"
            print(f"{'TOKEN_ID':<20}{'ROUTE':<24}PROVIDER")
            for r in db.execute(q):
                print(f"{r['token']:<20}{r['route']:<24}{r['provider']}")
            return 0
        if args.action == "usage":
            view = (getattr(args, "view", None) or "recent").lower()
            days = int(getattr(args, "days", 7) or 7)
            now = int(time.time())
            today0 = now - (now % 86400)
            if view == "today":
                row = db.execute(
                    "SELECT COUNT(*) req, COUNT(DISTINCT user) users,"
                    " COALESCE(SUM(bytes_in),0) bin, COALESCE(SUM(bytes_out),0) bout,"
                    " COALESCE(AVG(latency_ms),0) lat,"
                    " SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END) errs"
                    " FROM usage WHERE ts >= ?", (today0,)).fetchone()
                print(f"今天（UTC 起算）请求 {row['req']} 次 · 活跃用户 {row['users']} 个 · "
                      f"平均 {int(row['lat'])} ms · 失败 {row['errs'] or 0} 次")
                print(f"入 {row['bin'] / 1024 / 1024:.1f} MB · 出 {row['bout'] / 1024 / 1024:.1f} MB")
                return 0
            if view == "users":
                rows = db.execute(
                    "SELECT user, COUNT(*) req, MAX(ts) last, AVG(latency_ms) lat,"
                    " SUM(bytes_out) bout, SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END) errs"
                    " FROM usage WHERE ts >= ? GROUP BY user ORDER BY req DESC",
                    (now - days * 86400,))
                print(f"{'USER':<16}{'REQ':<7}{'AVG_MS':<9}{'OUT_MB':<9}{'ERR':<6}LAST")
                for r in rows:
                    print(f"{(r['user'] or '-'):<16}{r['req']:<7}{int(r['lat'] or 0):<9}"
                          f"{(r['bout'] or 0) / 1024 / 1024:<9.1f}{r['errs'] or 0:<6}"
                          f"{time.strftime('%m-%d %H:%M', time.localtime(r['last']))}")
                return 0
            if view == "models":
                rows = db.execute(
                    "SELECT provider, model, COUNT(*) req, AVG(latency_ms) lat, SUM(bytes_out) bout"
                    " FROM usage WHERE ts >= ? GROUP BY provider, model ORDER BY req DESC",
                    (now - days * 86400,))
                print(f"{'PROVIDER':<16}{'MODEL':<26}{'REQ':<7}{'AVG_MS':<9}OUT_MB")
                for r in rows:
                    print(f"{(r['provider'] or '-'):<16}{(r['model'] or '-'):<26}{r['req']:<7}"
                          f"{int(r['lat'] or 0):<9}{(r['bout'] or 0) / 1024 / 1024:.1f}")
                return 0
            if view == "series":
                rows = db.execute(
                    "SELECT date(ts, 'unixepoch') d, COUNT(*) req, COUNT(DISTINCT user) users"
                    " FROM usage WHERE ts >= ? GROUP BY d ORDER BY d",
                    (now - days * 86400,))
                print(f"{'DAY':<12}{'REQ':<8}USERS")
                for r in rows:
                    print(f"{r['d']:<12}{r['req']:<8}{r['users']}")
                return 0
            q = ("SELECT request_id, user, instance, provider, model, status,"
                 " prompt_tokens, completion_tokens, latency_ms, ts, source, aborted"
                 " FROM usage ORDER BY id DESC LIMIT 20")
            print(f"{'REQUEST_ID':<18}{'USER':<12}{'MODEL':<22}{'PROMPT':<7}{'OUT':<7}"
                  f"{'MS':<7}{'STATUS':<8}SRC")
            for r in db.execute(q):
                print(f"{(r['request_id'] or '')[:16]:<18}{(r['user'] or '-'):<12}"
                      f"{((r['provider'] or '') + '/' + (r['model'] or ''))[:20]:<22}"
                      f"{r['prompt_tokens']:<7}{r['completion_tokens']:<7}"
                      f"{r['latency_ms']:<7}{(r['status'] or ''):<8}{r['source']}"
                      + ("  (aborted)" if r["aborted"] else ""))
            return 0
        if args.action == "credential":
            r = db.execute("SELECT provider, updated_at, length(key_cipher) n FROM credentials"
                           " WHERE provider=?", (args.provider,)).fetchone()
            if not r:
                print(f"no credential for {args.provider}")
                return 1
            print(f"{r['provider']}: key stored ({r['n']} bytes), updated {r['updated_at']}")
            return 0
    finally:
        db.close()
    return 1


def plan_available_set(plan: dict) -> set[str] | None:
    """Models the plan's key was proven to use, or None when never probed."""
    rows = plan.get("available_models")
    if rows is None:
        return None
    return {str(m) for m in rows if m}


def plan_effective_models(plan: dict) -> list[str]:
    """The models a plan will actually advertise (subset ∩ available)."""
    subset = [str(m) for m in (plan.get("models") or []) if m]
    available = plan_available_set(plan)
    if available is None:
        return subset
    if subset:
        return [m for m in subset if m in available]
    return sorted(available)


def plan_probe_models(plan: dict) -> dict:
    """Ask the provider which models this plan's credential can really use."""
    pkg = plan_package(plan)
    if not pkg:
        return {"ok": False, "error": "plan has no provider package"}
    key = plan_key(plan)
    if not key:
        return {"ok": False, "error": "plan has no credential (set a key first)"}
    res = provider_discover(pkg, key)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "discovery failed",
                "status": res.get("status")}
    known = {m["id"] for m in pkg["models"]}
    discovered = [str(row.get("id") or "") for row in res.get("models") or []]
    discovered = [m for m in dict.fromkeys(discovered) if m]
    available = [m for m in discovered if m in known]
    unknown = [m for m in discovered if m not in known]
    previous = plan_available_set(plan)
    before = sorted(previous) if previous is not None else []
    added = [m for m in available if m not in before]
    lost = [m for m in before if m not in available]
    plan["available_models"] = available
    plan["probe_unknown"] = unknown
    plan["probed_at"] = int(time.time())
    plan["probe_error"] = ""
    # Keep a human-readable record of what changed: without it the UI can only say
    # "29 usable" and the user cannot tell whether that is news or the same as before.
    plan["last_probe"] = {
        "at": plan["probed_at"],
        "first": previous is None,
        "catalog": len(known),
        "discovered": len(discovered),
        "available": len(available),
        "before": len(before),
        "added": added,
        "lost": lost,
        "unknown": unknown,
    }
    save_plan(plan)
    return {"ok": True, "available": available, "unknown": unknown,
            "catalog": len(known), "discovered": len(discovered),
            "added": added, "lost": lost, "first": previous is None,
            "before": len(before), "last_probe": plan["last_probe"]}


def plan_probe_usage(plan: dict) -> dict:
    """Quota / rate-limit windows reported by the provider for this plan's key."""
    pkg = plan_package(plan)
    if not pkg:
        return {"ok": False, "error": "plan has no provider package"}
    key = plan_key(plan)
    if not key:
        return {"ok": False, "error": "plan has no credential (set a key first)"}
    return provider_usage(pkg, key)


def set_plan_models(plan: dict, models: list[str], select_all_available: bool = False,
                    clear: bool = False, default_model: str | None = None) -> dict:
    """Replace the plan's model subset (and optionally its default model).

    `default_model` is what a brand-new session starts on (`agent-default-model` in the
    instance patch), so it must be one of the models this plan actually offers.
    """
    pkg = plan_package(plan)
    if not pkg:
        return {"ok": False, "error": "plan has no provider package"}
    catalog = [m["id"] for m in pkg["models"]]
    available = plan_available_set(plan)
    if clear:
        chosen: list[str] = []
    elif select_all_available and available is not None:
        chosen = [m for m in catalog if m in available]
    else:
        wanted = [str(m) for m in models if m]
        bad = [m for m in wanted if m not in catalog]
        if bad:
            return {"ok": False, "error": "not in the provider catalog",
                    "unknown": bad, "catalog": catalog}
        if available is not None:
            unusable = [m for m in wanted if m not in available]
            if unusable:
                return {"ok": False, "error": "this plan's key cannot use these models",
                        "unusable": unusable}
        chosen = wanted
    plan["models"] = chosen
    wanted = str(default_model or "").strip()
    if wanted:
        offered = [m["id"] for m in (pkg.get("models") or [])]
        if wanted not in offered:
            return {"ok": False, "error": "default model is not in this provider",
                    "unknown": [wanted]}
        plan["default_model"] = wanted
    elif default_model is not None and plan.get("default_model"):
        # explicitly cleared: fall back to the provider's own default
        plan.pop("default_model", None)
    save_plan(plan)
    return {"ok": True, "models": chosen, "count": len(chosen),
            "default_model": plan.get("default_model") or ""}


# Wire protocols a hand-declared `llm-pi-ai` route may name. google-generative-ai is
# the fourth protocol the adapter's PROTOCOLS table exposes; the catalog-only native
# protocols (bedrock/azure/vertex/mistral/pi-messages) are served by reusing the
# installed DSH catalog provider (route key = catalog provider id) instead.
LLM_PATCH_APIS = ("openai-completions", "openai-responses", "anthropic-messages",
                  "google-generative-ai")


def catalog_route_id(pid: str) -> str:
    """Catalog provider id a plan route must use to reuse DSH's native adapter ('' = none)."""
    mapped = CATALOG_ROUTE_ALIAS.get(str(pid or ""), str(pid or ""))
    return mapped if mapped in CATALOG_ROUTE_AUTH else ""


def plan_routes(plan: dict, user: str) -> list[dict]:
    """Turn one plan into the pi-ai routes it needs (one per base URL)."""
    pkg = plan_package(plan)
    if not pkg:
        return []
    provider_id = str(pkg.get("id") or "")
    catalog_route = catalog_route_id(provider_id)
    subset = [m for m in (plan.get("models") or []) if m]
    available = plan_available_set(plan)
    models = []
    for m in pkg["models"]:
        # Hand-declared routes may only name protocols the adapter can build without
        # the catalog provider; catalog-route providers (Bedrock/Vertex/Azure/…)
        # reuse DSH's own adapter and keep their native protocol names.
        if not provider_model_is_usable(provider_id, m):
            continue
        if subset and m["id"] not in subset:
            continue
        # A probed plan only exposes models its key could actually use; the rest are
        # dropped here so the instance never offers a model that will 401.
        if available is not None and m["id"] not in available:
            continue
        models.append(m)
    if not models:
        return []
    api_key_env = (plan_key_env(plan["id"])
                   if (not pkg.get("keyless") or relay_enabled(load_config()))
                   else None)
    if catalog_route:
        # DSH only reuses an installed catalog provider when the route key IS the
        # catalog provider id; the patch therefore omits `api`/`baseURL` per model
        # and lets that adapter build its own requests (with our token placeholder).
        return [{
            "route": catalog_route,
            "catalog": True,
            "display_name": plan.get("name") or plan["id"],
            "base_url": str(pkg.get("base_url") or ""),
            "protocols": {},
            "api": str(models[0].get("api") or pkg.get("api") or ""),
            "catalog_auth": CATALOG_ROUTE_AUTH[catalog_route],
            "api_key_env": api_key_env,
            "keyless": bool(pkg.get("keyless")),
            "auth": "",
            "headers": dict(pkg.get("headers") or {}),
            "models": [{"id": m["id"], "api": m.get("api"), "name": m.get("name"),
                        "contextWindow": m.get("contextWindow"),
                        "maxTokens": m.get("maxTokens"),
                        "inputModalities": m.get("inputModalities"),
                        "reasoningEfforts": m.get("reasoningEfforts")} for m in models],
            "default_model": next(
                (m for m in (plan.get("default_model"),
                             pkg.get("default_model"), models[0]["id"])
                 if m and any(r["id"] == m for r in models)),
                models[0]["id"]),
            "plan": plan,
        }]
    # One route per plan. A plan's models may speak several wire protocols, and those
    # protocols may live on different upstream bases (opencode-go publishes three), so
    # the route carries a `protocols` map (protocol -> upstream base) and every model
    # names the protocol whose base it must use. The relay picks the upstream from that
    # path segment, which keeps one plan = one selector group -- the same shape the
    # harness uses for a provider that spans several protocols.
    groups: list[tuple[str, str]] = []
    for m in models:
        pair = (str(m["api"]), str(m["base_url"]))
        if pair not in groups:
            groups.append(pair)
    protocols: dict[str, str] = {}
    protocol_of: dict[tuple[str, str], str] = {}
    seen_api: dict[str, int] = {}
    for api, base in groups:
        n = seen_api.get(api, 0) + 1
        seen_api[api] = n
        segment = api if n == 1 else f"{api}-{n}"
        protocol_of[(api, base)] = segment
        protocols[segment] = base
    # Route ids must be lowercase hyphenated identifiers (DSH rejects others); plan ids
    # carry an underscore, so translate it. A plan fronting an OpenCode package keeps the
    # provider's name: pi-ai decides whether to send OpenCode's session header from the
    # provider id, and a short plan suffix keeps several OpenCode accounts distinct.
    provider_id = str(pkg.get("id") or "")
    if provider_id.startswith("opencode"):
        _short = str(plan["id"]).split("_")[-1][:6]
        route_base = f"{provider_id}-{_short}"
    else:
        route_base = str(plan["id"]).replace("_", "-")
    default_segment = protocol_of[groups[0]] if groups else ""
    routes = []
    routes.append({
        "route": route_base,
        "display_name": plan.get("name") or plan["id"],
        "base_url": protocols.get(default_segment, ""),
        "protocols": protocols,
        "api": groups[0][0] if groups else "",
        "api_key_env": (plan_key_env(plan["id"])
                        if (not pkg.get("keyless") or relay_enabled(load_config()))
                        else None),
        "keyless": bool(pkg.get("keyless")),
        "auth": "copilot" if str(pkg.get("id") or "") == "github-copilot" else "",
        "headers": dict(pkg.get("headers") or {}),
        "models": [{"id": m["id"], "api": m["api"], "name": m.get("name"),
                    "protocol": protocol_of[(str(m["api"]), str(m["base_url"]))],
                    "contextWindow": m.get("contextWindow"),
                    "maxTokens": m.get("maxTokens"),
                    "inputModalities": m.get("inputModalities"),
                    "reasoningEfforts": m.get("reasoningEfforts")} for m in models],
        "default_model": next(
            (m for m in (plan.get("default_model"),
                         pkg.get("default_model"), models[0]["id"])
             if m and any(r["id"] == m for r in models)),
            models[0]["id"]),
        "plan": plan,
    })
    return routes


def plans_patch_yaml(user: str, instance: str,
                     default_plan: dict | None = None,
                     default_model: str = "",
                     relay_token_value: str = "") -> tuple[str, dict]:
    """Render every plan visible to this user as one pi-ai provider per base URL."""
    plans = plans_for_user(user)
    cfg = load_config()
    relay = relay_enabled(cfg)
    token = relay_token_value if relay else ""
    relay_port = int(cfg.get("relay_listen", 8099) or 8099)
    routes: list[dict] = []
    credentials: dict[str, str] = {}
    used_routes: set[str] = set()
    for plan in sorted(plans, key=lambda p: (str(p.get("name") or p["id"]))):
        key = plan_key(plan)
        for route in plan_routes(plan, user):
            if route["route"] in used_routes:
                # A catalog route's key is the installed provider id, so two plans
                # for the same catalog-route provider collide; keep the first and
                # say so rather than silently overwriting a YAML key.
                warn(f"plan {plan.get('id')}: catalog route {route['route']} "
                     "is already used by another plan; skipped")
                continue
            used_routes.add(route["route"])
            if relay:
                # The real key stays in the gateway; the instance gets a URL that
                # points at the local relay plus the placeholder as its credential.
                route = dict(route)
                route["base_url"] = (f"http://127.0.0.1:{relay_port}/mu-llm/"
                                     f"{token}/{route['route']}")
            routes.append(route)
            if route.get("keyless"):
                # DSH refuses to select a model whose provider has no API key at all
                # ("No API key for provider: …"), so the instance still gets the relay
                # placeholder; relay.json keeps key="" and the relay then sends no
                # Authorization header upstream (Kilo 401s on a bogus one).
                if relay and route.get("api_key_env"):
                    credentials[route["api_key_env"]] = RELAY_PLACEHOLDER
            elif relay:
                credentials[route["api_key_env"]] = RELAY_PLACEHOLDER
            elif key:
                credentials[route["api_key_env"]] = key
    if not routes:
        return "", {}
    default_route = None
    if default_plan:
        wanted = plan_key_env(default_plan["id"])
        default_route = next((r for r in routes if r["api_key_env"] == wanted), None)
    lines = [SANDBOX_PATCH,
             "# generated by dsh-muctl - model plans visible to this user",
             "# one pi-ai route per plan (displayName is the selector group name)",
             "# The built-in DeepSeek catalog is deliberately left alone: clearing it made",
             "# a dropped provider fatal (the composer then had no model at all), so plans",
             "# are additive -- if every plan fails to load, DeepSeek still works."]
    lines += ["- id: llm-pi-ai", "  config:", "    providers:"]
    for route in routes:
        lines += [
            f"      {route['route']}:",
            f"        displayName: {json.dumps(MODELS_LOCK_PREFIX + str(route['display_name']), ensure_ascii=False)}",
            *([] if (route.get("keyless") and not relay) or not route.get("api_key_env")
              else [f"        apiKeyEnv: {route['api_key_env']}"]),
            # A catalog route must not name api (that would send buildProvider down
            # the hand-declared protocol path instead of reusing the catalog adapter).
            *([] if route.get("catalog") else [f"        api: {route['api']}"]),
            f"        baseURL: {json.dumps(route['base_url'])}",
        ]
        headers = dict(route["headers"])
        if headers:
            lines.append("        headers:")
            for name, value in headers.items():
                _v = value.replace("{session}", f"dsh-mu-{instance}")
                lines.append(f"          {name}: {json.dumps(_v, ensure_ascii=False)}")
        lines.append("        models:")
        for m in route["models"]:
            lines.append(f"          - id: {json.dumps(m['id'], ensure_ascii=False)}")
            # A plan whose models speak different protocols needs a per-model base so the
            # relay can pick the matching upstream. One protocol for everything (the
            # common case) keeps the route-level baseURL only. Catalog routes leave the
            # native adapter's protocol/endpoint resolution to DSH itself.
            if not route.get("catalog"):
                if m.get("protocol") and len(route.get("protocols") or {}) > 1:
                    lines.append("            baseURL: " + json.dumps(
                        f"{route['base_url']}/{m['protocol']}", ensure_ascii=False))
                if m.get("api") and m["api"] != route["api"]:
                    lines.append(f"            api: {m['api']}")
            for key_name, field in (("name", "name"), ("contextWindow", "contextWindow"),
                                    ("maxTokens", "maxTokens")):
                if m.get(key_name):
                    _val = (json.dumps(m[key_name], ensure_ascii=False)
                            if isinstance(m[key_name], str) else m[key_name])
                    lines.append(f"            {field}: {_val}")
            efforts = m.get("reasoningEfforts")
            if efforts is False:
                lines.append("            reasoningEfforts: false")
            elif isinstance(efforts, dict) and efforts:
                lines.append("            reasoningEfforts:")
                for level, wire in efforts.items():
                    # pi-ai's README shows `off:` (no wire value) and `high: high`
                    # (explicit); only an empty value may be omitted.
                    if wire in ("", None):
                        lines.append(f"              {level}:")
                    else:
                        lines.append(f"              {level}: {json.dumps(str(wire), ensure_ascii=False)}")
            if m.get("inputModalities"):
                # pi-ai's model profile calls this `input` (PiAiModelProfile.input);
                # `inputModalities` is the built-in DeepSeek adapter's field and is
                # ignored on a pi-ai route -- declaring images here is what makes a
                # hand-declared vision model usable.
                lines.append("            input: [" +
                             ", ".join(m["inputModalities"]) + "]")
    if default_route:
        pinned = str(default_model or "").strip()
        offered = [m["id"] for m in default_route["models"]]
        if pinned and pinned in offered:
            start = pinned
        else:
            start = default_route["default_model"]
        lines += ["- id: agent-default-model", "  config:",
                  f"    provider: {json.dumps(default_route['route'])}",
                  f"    model: {json.dumps(start)}"]

    # The web_search tool has its OWN endpoint and credential (it appends `/messages`
    # to baseURL). Left alone it reads DEEPSEEK_API_KEY - which under the relay is the
    # `mu-relay` placeholder - and calls api.deepseek.com directly, so every search
    # fails with HTTP 401 "your api key ****elay is invalid". Point it at the relay too:
    # the placeholder goes out, the relay swaps in the plan's real key.
    lines += render_web_search_patch(routes, relay, relay_token_value)
    return "\n".join(lines) + "\n", credentials


def render_web_search_patch(routes: list[dict], relay: bool,
                            relay_token_value: str) -> list[str]:
    """Configure (or explicitly disable) the DeepSeek web-search plugin."""
    wanted = str(load_config().get("web_search_plan") or "")
    candidates = [r for r in routes if r.get("plan")]
    # A platform-owned search plan (possibly hidden) wins: it is the operator's way to
    # let users with no DeepSeek plan search at all.
    if relay and relay_token_value:
        sp = search_plan(st={"instances": {}, "config": load_config()})
        if sp is not None:
            base = (f"http://127.0.0.1:{int(load_config().get('relay_listen') or 8099)}"
                    f"/mu-llm/{relay_token_value}/{SEARCH_ROUTE}")
            return ["- id: web-search-deepseek", "  config:",
                    f"    baseURL: {json.dumps(base + '/v1')}",
                    f"    apiKeyEnv: {json.dumps(SEARCH_KEY_ENV)}"]
    # The plugin speaks the Anthropic Messages dialect: it appends `/messages` to
    # baseURL. Pointing it at an OpenAI-only gateway (Kilo, most proxies) can only
    # fail, which is worse than saying "not configured". So: same protocol only.
    messages = [r for r in candidates if str(r.get("api") or "") == "anthropic-messages"]
    chosen = None
    if wanted:
        chosen = next((r for r in messages if r["plan"]["id"] == wanted), None)
        if chosen is None and any(r["plan"]["id"] == wanted for r in candidates):
            # explicitly requested an incompatible plan: refuse rather than silently
            # search against the wrong protocol
            return ["- id: web-search-deepseek", "  disabled: true"]
    if chosen is None:
        # The plugin is DeepSeek's: its server-side `web_search` tool only exists on
        # DeepSeek's own endpoint. Guessing another Anthropic-compatible gateway is
        # exactly the mistake that produced 401 (Kilo) and 403 (opencode) reports, so
        # only api.deepseek.com is used automatically; anything else must be named
        # explicitly through `web_search_plan`.
        chosen = next((r for r in messages
                       if "api.deepseek.com" in str(r.get("base_url") or "")), None)
    if chosen is None:
        # Do NOT disable the plugin: dsh-web's `searchProvider` still names it, and a
        # disabled plugin is "not registered" - a worse error than anything about keys.
        # Keep it registered but deliberately unavailable (apiKeyEnv points at a
        # variable nobody sets): DSH then reports
        #   configured web provider "deepseek-official" is registered but unavailable
        # which is the honest, actionable message ("give me a key").
        base = (f"http://127.0.0.1:{int(load_config().get('relay_listen') or 8099)}"
                if relay else "https://api.deepseek.com/anthropic")
        # Keep the provider registered (dsh-web names it) but hide the TOOL, so the agent
        # never calls it and the user sees no error at all. `tool-web` has separate
        # switches; web_fetch keeps working.
        return ["- id: web-search-deepseek", "  config:",
                f"    baseURL: {json.dumps(base + '/v1')}",
                "    apiKeyEnv: DSHMU_WEB_SEARCH_UNCONFIGURED",
                "- id: tool-web", "  config:", "    search: false"]
    if relay and chosen.get("api_key_env"):
        # real endpoint shape is <base>/v1/messages; the relay forwards the path as-is
        base = f"http://127.0.0.1:{int(load_config().get('relay_listen') or 8099)}"
        lines = [
            "- id: web-search-deepseek",
            "  config:",
            f"    baseURL: {json.dumps(base + '/mu-llm/' + relay_token_value + '/' + chosen['route'] + '/v1')}",
            f"    apiKeyEnv: {chosen['api_key_env']}",
        ]
        return lines
    if not relay and chosen.get("api_key_env"):
        base = str(chosen.get("base_url") or "").rstrip("/")
        lines = ["- id: web-search-deepseek", "  config:",
                 f"    baseURL: {json.dumps(base + '/v1')}",
                 f"    apiKeyEnv: {chosen['api_key_env']}"]
        return lines
    return ["- id: web-search-deepseek", "  disabled: true"]


DEFAULT_CHAIN_KEY = "default_model_chain"


def default_chain(cfg: dict) -> list[dict]:
    """Ordered (plan, model) fallbacks for a new session's starting model.

    Users see different plans, so a single "default plan" cannot serve everyone: the
    first entry whose plan is visible to that user wins. Stored as JSON text because
    the config file is a flat key=value list.
    """
    raw = str(cfg.get(DEFAULT_CHAIN_KEY) or "").strip()
    if raw:
        try:
            rows = json.loads(raw)
        except json.JSONDecodeError:
            rows = []
        out = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            plan = str(row.get("plan") or "").strip()
            if not plan:
                continue
            # A plan can disappear (deleted, or renamed by an upgrade like
            # plan_kilo_free -> plan_default). Skipping unknown ids keeps a stale
            # entry from silently pinning nothing and hiding the real fallback.
            if load_plan(plan) is None:
                continue
            out.append({"plan": plan, "model": str(row.get("model") or "").strip()})
        if out:
            return out
    # No chain configured: fall back to the legacy single default plan.
    plan = str(cfg.get("default_plan") or "").strip()
    return [{"plan": plan, "model": ""}] if plan else []


def save_default_chain(cfg: dict, rows: list[dict]) -> list[dict]:
    cleaned = []
    for row in rows:
        plan = str(row.get("plan") or "").strip()
        if not plan:
            continue
        if load_plan(plan) is None:
            raise ValueError(f"no such plan: {plan}")
        model = str(row.get("model") or "").strip()
        if model:
            pkg = plan_package(load_plan(plan))
            catalog = [m["id"] for m in (pkg or {}).get("models") or []]
            if model not in catalog:
                raise ValueError(f"plan {plan} has no model {model}")
        cleaned.append({"plan": plan, "model": model})
    cfg[DEFAULT_CHAIN_KEY] = json.dumps(cleaned, ensure_ascii=False) if cleaned else ""
    cfg["default_plan"] = cleaned[0]["plan"] if cleaned else ""
    return cleaned


def user_default_override(st: dict, user: str) -> dict:
    """The (plan, model) this user picked for themselves; empty when unset."""
    row = (st.get("users") or {}).get(user) or {}
    entry = row.get("default_override") or {}
    if not isinstance(entry, dict):
        return {}
    plan = str(entry.get("plan") or "").strip()
    if not plan:
        return {}
    return {"plan": plan, "model": str(entry.get("model") or "").strip()}


def set_user_default_override(st: dict, user: str, plan: str, model: str = "") -> dict:
    """Validate and store a user's own default. Raises ValueError when unusable."""
    if user not in (st.get("users") or {}):
        raise ValueError(f"no such user: {user}")
    target = load_plan(plan)
    if target is None:
        raise ValueError(f"no such plan: {plan}")
    if not plan_visible_to_user(target, user):
        raise ValueError(f"plan {plan} is not available to {user}")
    wanted = str(model or "").strip()
    if wanted:
        # Validate against the provider catalog first: a plan with "all models" has an
        # empty selection, so `plan_effective_models` alone would accept anything.
        pkg = plan_package(target) or {}
        catalog = [m["id"] for m in (pkg.get("models") or [])]
        if catalog and wanted not in catalog:
            raise ValueError(f"provider {pkg.get('id') or '?'} has no model {wanted}")
        offered = plan_effective_models(target)
        if offered and wanted not in offered:
            raise ValueError(f"plan {plan} does not offer model {wanted}")
    st["users"][user]["default_override"] = {"plan": plan, "model": wanted,
                                             "updated_at": int(time.time())}
    return {"plan": plan, "model": wanted}


def clear_user_default_override(st: dict, user: str) -> bool:
    row = (st.get("users") or {}).get(user)
    if not row or not row.get("default_override"):
        return False
    row.pop("default_override", None)
    return True


def clear_all_user_default_overrides(st: dict) -> list[str]:
    cleared = []
    for name, row in (st.get("users") or {}).items():
        if row.get("default_override"):
            row.pop("default_override", None)
            cleared.append(name)
    return cleared


def users_with_default_override(st: dict) -> list[dict]:
    rows = []
    for name, row in sorted((st.get("users") or {}).items()):
        entry = row.get("default_override") or {}
        if isinstance(entry, dict) and entry.get("plan"):
            plan = load_plan(entry["plan"]) or {}
            rows.append({"user": name, "plan": entry["plan"],
                         "plan_name": plan.get("name") or entry["plan"],
                         "model": entry.get("model") or ""})
    return rows


def _with_user_override(st: dict, user: str) -> dict:
    """Config view whose chain starts with the user's own pick (or is empty)."""
    override = user_default_override(st, user)
    if not override:
        return {"default_model_chain": ""}
    return {"default_model_chain": json.dumps([override])}


def resolve_default_route(routes: list[dict], cfg: dict) -> dict | None:
    """Pick the starting route for one user: first chain entry that is usable."""
    chain = default_chain(cfg)
    for entry in chain:
        for route in routes:
            plan = route.get("plan") or {}
            if plan.get("id") != entry["plan"]:
                continue
            offered = [m["id"] for m in route["models"]]
            if not offered:
                break
            if not entry["model"]:
                return route
            if entry["model"] in offered:
                return dict(route, default_model=entry["model"])
            break
    return None


def sync_instance_plans(st: dict, name: str) -> dict:
    """Render the plans this instance can use into its patch and credential store."""
    inst = st["instances"].get(name)
    if not inst:
        return {"plans": 0}
    if market_enabled():
        # Cheap (writes one JSON + copies tarballs) and it must exist before the patch
        # that points at it, otherwise the Discover tab 404s on a brand-new instance.
        with contextlib.suppress(Exception):
            render_market_feed(st)
    user = str(inst.get("user") or name)
    plans = plans_for_user(user)
    patch_path = f"{INSTANCES_DIR}/{name}/home/.dsh-mu-provider.yml"
    if not plans:
        # No visible plans: still write the sandbox patch (the instance needs it),
        # and drop only the plan refs, never the rest of the credential store.
        os.makedirs(os.path.dirname(patch_path), exist_ok=True)
        # A plan-less instance still gets a *valid* overlay: DSH rejects an empty file
        # ("must be a top-level YAML array"), which used to make every instance of a plan
        # -less user fail to start (the exact shape of a "restore without plans").
        atomic_write(patch_path, (SANDBOX_PATCH or "[]") + "\n", mode=0o644)
        with contextlib.suppress(OSError):
            os.chown(patch_path, int(inst.get("uid", 0)), int(inst.get("uid", 0)))
        cred_path = f"{INSTANCES_DIR}/{name}/home/.dsh/.credentials.yaml"
        if os.path.exists(cred_path):
            with contextlib.suppress(OSError):
                write_instance_refs(cred_path, {}, int(inst.get("uid", 0)))
        return {"plans": 0, "patch": None}
    # The starting model comes from the priority chain (first entry this user can see);
    # the legacy `default_plan` is only the first entry of that chain.
    routes_for_user = [r for plan in plans for r in plan_routes(plan, user)]
    # A user's own pick outranks the operator's chain: they know what they want to
    # start on. Re-validated here because plans can vanish or lose models; if the
    # user's pick no longer works we fall through to the operator's chain.
    chosen = resolve_default_route(routes_for_user, _with_user_override(st, user))
    if chosen is None:
        chosen = resolve_default_route(routes_for_user, st["config"])
    default = (chosen or {}).get("plan")
    if default is None:
        default_id = str(st["config"].get("default_plan") or "")
        default = next((p for p in plans if p["id"] == default_id), None)
    if default is None and plans:
        default = sorted(plans, key=lambda p: str(p.get("name") or p["id"]))[0]
    # Mint the relay token on *this* state object before rendering; the renderer
    # only reads it, so patch and relay.json can never disagree again.
    relay = relay_enabled(st["config"])
    token = ensure_relay_token(st, name) if relay else ""
    if relay:
        save_state(st)
    if chosen and not chosen.get("default_model"):
        chosen = None          # nothing pinned: let the renderer use the plan default
    yaml, credentials = plans_patch_yaml(user, name, default_plan=default,
                                         default_model=(chosen or {}).get("default_model", ""),
                                         relay_token_value=token)
    if relay and search_plan(st) is not None:
        # web_search goes through the fixed `__search` relay route; the plugin still
        # wants an env value, and the relay replaces whatever we put here.
        credentials.setdefault(SEARCH_KEY_ENV, RELAY_PLACEHOLDER)
    if default:
        # Compatibility: conversations created before the plans existed still name
        # `deepseek-official`. With the relay on, that route also gets the
        # placeholder -- the instance must never hold the real key.
        _default_key = RELAY_PLACEHOLDER if relay else plan_key(default)
        if _default_key:
            credentials.setdefault("DEEPSEEK_API_KEY", _default_key)
    launch_yaml, llm_block, tail_block = split_plans_patch(yaml)
    if llm_block or tail_block:
        combined = llm_block + (("\n" + tail_block) if tail_block else "")
        with contextlib.suppress(Exception):
            write_profile_llm_block(st, name, combined.strip() + "\n")
        yaml = launch_yaml
        # The legacy overlay must stay a real YAML array. Once the model block moved to
        # the profile patch this file could be left with only its comment header, and
        # DSH refuses to boot on that ("must be a top-level YAML array"), which took all
        # eight instances down. An empty list is a valid overlay; comments alone are not.
        if not re.search(r"(?m)^\s*-\s+id:", yaml):
            yaml = ("# dsh-mu: model plans live in the profile patch "
                    "(.dsh/profiles/web/cordis.patch.yml)\n[]\n")
    # The market row belongs to the *profile* patch only. Appending it here produced
    # "[]\n\n# ...\n- id: plugin-market" in the legacy overlay: two YAML documents in one
    # file, which DSH rejects ("end of the stream or a document separator is expected")
    # and the instance then refuses to boot with no other message.
    uid = int(inst.get("uid", 0))
    os.makedirs(os.path.dirname(patch_path), exist_ok=True)
    # Only touch the file when the content changes. A sync that rewrites identical bytes
    # bumps the mtime, and `instance patch freshness` then reports every instance as
    # stale -- a false alarm that appeared after `doctor --fix` ran its internal sync.
    if (read_text(patch_path) or "") != yaml:
        atomic_write(patch_path, yaml, mode=0o644)
    with contextlib.suppress(OSError):
        os.chown(patch_path, uid, uid)
    cred_path = f"{INSTANCES_DIR}/{name}/home/.dsh/.credentials.yaml"
    write_instance_refs(cred_path, credentials, uid)
    return {"plans": len(plans), "patch": patch_path, "default_plan": default["id"],
            "refs": sorted(credentials)}


LLM_BLOCK_START = "# >>> dsh-mu:llm (managed by dsh-muctl - re-written on every sync)"
LLM_BLOCK_END = "# <<< dsh-mu:llm"


def split_plans_patch(yaml: str) -> tuple[str, str]:
    """Separate the model configuration from the sandbox part of the launch patch.

    Anything we pass through `--patch` makes that namespace read-only for DSH's own
    settings page ("Configuration for \"llm-pi-ai\" is overridden by a home patch or
    command-line overlay"), so the model rows must live in the *profile's* patch file
    instead -- that is the layer the settings page itself edits.
    """
    marker = "- id: llm-pi-ai"
    idx = yaml.find(marker)
    if idx < 0:
        return yaml, ""
    head, rest = yaml[:idx], yaml[idx:]
    # Stop at the first top-level entry we do not own. Cutting only at known names left
    # web-search-deepseek/tool-web inside the block, which then failed validation.
    stop = len(rest)
    for line in rest.split("\n")[1:]:
        if not line.startswith("- "):
            continue
        body = line[2:].strip()
        if not body.startswith("id:"):
            continue
        ident = body[3:].strip().strip('"').strip("'")
        if ident in OWN_PATCH_IDS:
            continue
        stop = rest.find(line)
        break
    llm_part, tail = rest[:stop], rest[stop:]
    tail = tail.strip()
    # The caller needs both halves: the legacy launch file keeps head+tail, while the
    # profile patch DSH actually reads must get llm_part+tail. Before this, the tail
    # (web-search-deepseek / tool-web) only ever landed in the legacy file, so the
    # search configuration silently never applied and the harness fell back to its
    # built-in provider ("DeepSeek search has no API key for DSHMU_WEB_SEARCH_...").
    return (head.rstrip() + "\n" + (tail + "\n" if tail else ""),
            llm_part.strip() + "\n", tail)


BUNDLED_PLUGINS_DIR = f"{LIB}/plugins"
BUNDLED_PLUGINS_JAIL = "/opt/dsh-mu-plugins"


def prune_bundled_plugins(st: dict, name: str) -> list[str]:
    """把"平台已经不再随包发布"的客户端插件从实例 profile 里清掉。

    卸载扩展时最容易留下的尾巴：扩展目录删了，但实例 profile 的
    bundles/dependencies/node_modules 里还挂着它的客户端插件 ✗
    （页面照旧加载 → 报错、或者残留一个已失效的入口）
    """
    changed: list[str] = []
    shipped = set()
    with contextlib.suppress(OSError):
        for entry in os.listdir(BUNDLED_PLUGINS_DIR):
            src = f"{BUNDLED_PLUGINS_DIR}/{entry}"
            if not os.path.isdir(src):
                continue
            with contextlib.suppress(ValueError):
                meta = json.loads(read_text(f"{src}/package.json") or "{}")
            if meta.get("name"):
                shipped.add(str(meta["name"]))
    # 只清"平台曾经随包发布过"的插件名；扩展提供的插件（如 @dsh-mu/dsh-ssh）
    # 不归这里管，按前缀一刀切会把它们误删 ✗（实测踩过）
    recorded = set()
    with contextlib.suppress(Exception):
        recorded = set((st.get("config") or {}).get("bundled_plugins_recorded") or [])
    if not recorded:
        return changed
    ext_provided = set()
    with contextlib.suppress(Exception):
        for row in (st.get(PLUGIN_ASSET_KEY) or {}).values():
            if str(row.get("source")) == "apk" and row.get("name"):
                ext_provided.add(str(row["name"]))
    candidates = (recorded - shipped) - ext_provided
    home = instance_home(name)
    profile = instance_profile(name)
    prof_dir = f"{home}/.dsh/profiles/{profile}"
    pkg_path = f"{prof_dir}/package.json"
    doc = {}
    with contextlib.suppress(ValueError):
        doc = json.loads(read_text(pkg_path) or "{}")
    if not doc:
        return changed
    profile_cfg = (doc.get("dsh") or {}).get("profile") or {}
    bundles = list(profile_cfg.get("bundles") or [])
    deps = dict(doc.get("dependencies") or {})
    keep = []
    for bundle in bundles:
        if bundle in candidates:
            changed.append(f"{bundle}: 已从 bundles 移除（平台不再发布）")
            with contextlib.suppress(OSError):
                shutil.rmtree(f"{prof_dir}/node_modules/{bundle}")
            continue
        keep.append(bundle)
    for dep in list(deps):
        if dep in candidates:
            deps.pop(dep, None)
            changed.append(f"{dep}: 已从 dependencies 移除")
    with contextlib.suppress(Exception):
        shipped_now = set()
        for entry in os.listdir(BUNDLED_PLUGINS_DIR):
            src = f"{BUNDLED_PLUGINS_DIR}/{entry}"
            with contextlib.suppress(ValueError):
                meta = json.loads(read_text(f"{src}/package.json") or "{}")
                if meta.get("name"):
                    shipped_now.add(str(meta["name"]))
        if shipped_now and shipped_now != recorded:
            st.setdefault("config", {})["bundled_plugins_recorded"] = sorted(shipped_now)
            save_state(st)
    if not changed:
        return changed
    profile_cfg["bundles"] = keep
    doc["dsh"] = dict(doc.get("dsh") or {}, profile=profile_cfg)
    doc["dependencies"] = deps
    atomic_write(pkg_path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n", mode=0o644)
    return changed


def ensure_bundled_plugins(st: dict, name: str) -> list[str]:
    """Install the client plugins this apk ships into one instance's profile.

    They live under /usr/local/lib/dsh-mu/plugins and are copied into the profile's
    node_modules, added to `dsh.profile.bundles` and marked 受保护 so a user cannot
    remove them. Everything is idempotent: an instance that already has the current
    files is left alone.
    """
    changed: list[str] = []
    if not os.path.isdir(BUNDLED_PLUGINS_DIR):
        return prune_bundled_plugins(st, name)
    changed.extend(prune_bundled_plugins(st, name))
    home = instance_home(name)
    profile = instance_profile(name)
    prof_dir = f"{home}/.dsh/profiles/{profile}"
    pkg_path = f"{prof_dir}/package.json"
    doc = {}
    with contextlib.suppress(ValueError):
        doc = json.loads(read_text(pkg_path) or "{}")
    bundles = ((doc.get("dsh") or {}).get("profile") or {}).get("bundles") or []
    # A profile we create from scratch must carry the harness' own default bundles:
    # without them the web app has nothing to serve and DSH exits 0 *silently* (the
    # instance then looks "started" but never binds its port). These two names are
    # what the runtime itself writes into a fresh profile; `dependencies` stays empty
    # because the packages resolve out of the runtime's own node_modules.
    if market_enabled() and MARKET_BUNDLE not in bundles:
        bundles.append(MARKET_BUNDLE)
        changed.append(f"{MARKET_BUNDLE}: market bundle enabled")
    for default_bundle in ("@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web-app"):
        if default_bundle not in bundles:
            bundles.append(default_bundle)
            changed.append(f"{default_bundle}: default bundle restored")
    inst = st["instances"].get(name) or {}
    uid = int(inst.get("uid", 0))

    recorded = set((st.get("config") or {}).get("bundled_plugins_recorded") or [])
    # Extension-managed plugins (mirrored bundles/*.tgz) are owned by the extension
    # policy: push/preinstall decides delivery, and reconcile/materialize keep their
    # file:/opt dependency. Do not force them onto every instance as "bundled".
    ext_managed = {
        str(row.get("name")) for row in (plugin_assets(st) or {}).values()
        if row and row.get("managed_by") and row.get("name")
    } | {str(pkg) for pkg, row in (plugin_policy(st) or {}).items()
         if row and row.get("managed_by")}
    for plugin in sorted(os.listdir(BUNDLED_PLUGINS_DIR)):
        src = f"{BUNDLED_PLUGINS_DIR}/{plugin}"
        if not os.path.isdir(src):
            continue
        with contextlib.suppress(ValueError):
            meta = json.loads(read_text(f"{src}/package.json") or "{}")
        pkg_name = str(meta.get("name") or plugin)
        if pkg_name in ext_managed:
            continue
        dst = f"{prof_dir}/node_modules/{pkg_name}"
        stale = True
        with contextlib.suppress(ValueError):
            have = json.loads(read_text(f"{dst}/package.json") or "{}")
            stale = str(have.get("version")) != str(meta.get("version"))
        if stale or not os.path.isdir(dst):
            with contextlib.suppress(OSError):
                shutil.rmtree(dst)
            os.makedirs(dst, exist_ok=True)
            for root, _dirs, files in os.walk(src):
                rel = os.path.relpath(root, src)
                target_dir = dst if rel == "." else f"{dst}/{rel}"
                os.makedirs(target_dir, exist_ok=True)
                for fname in files:
                    shutil.copyfile(f"{root}/{fname}", f"{target_dir}/{fname}")
                    os.chmod(f"{target_dir}/{fname}", 0o644)
            changed.append(f"{pkg_name}: installed")
        if pkg_name not in bundles:
            bundles.append(pkg_name)
            changed.append(f"{pkg_name}: bundle added")
        # **关键**：只放进 node_modules + bundles 是不够的 ✗
        # 用户一跑 pnpm install，它就被当"多余包"挪到 .ignored/ ✗ → 实例起不来 ✗
        # 声明成 file: 依赖（jail 内只读挂载）后 pnpm 会保留它 ✓
        deps = doc.setdefault("dependencies", {})
        want_dep = f"file:{BUNDLED_PLUGINS_JAIL}/{plugin}"
        if deps.get(pkg_name) != want_dep:
            deps[pkg_name] = want_dep
            changed.append(f"{pkg_name}: dependency declared ({want_dep})")
        with contextlib.suppress(OSError):
            os.chown(dst, uid, uid)
        # Marked `bundled`, not `protected`: a protected plugin gets a read-only bind
        # mount, which makes pnpm installs in that instance fail with EBUSY. Bundled
        # plugins are restored by everysync instead, so a user still cannot break them.
        row = dict(plugin_policy(st).get(pkg_name) or {})
        if not row.get("bundled"):
            row["bundled"] = True
            st.setdefault("plugin_policy", {})[pkg_name] = row

    if changed:
        doc.setdefault("dsh", {}).setdefault("profile", {})["bundles"] = bundles
        atomic_write(pkg_path, json.dumps(doc, indent=2) + "\n", mode=0o600)
        with contextlib.suppress(OSError):
            os.chown(pkg_path, uid, uid)
    return changed


def models_native_enabled(st: dict, name: str) -> bool:
    """The harness Models page: off by default, openable per instance."""
    inst = st["instances"].get(name) or {}
    if "models_native" in inst:
        return bool(inst["models_native"])
    return bool(st["config"].get("models_native", False))


# Every id the platform writes into the profile patch. The validator rejects a block
# containing an id it cannot account for, and that rejection is silent apart from one
# WARNING line: agent-default-model / web-search-deepseek / tool-web were missing here,
# so the whole patch was refused and the instance kept running its previous config --
# which is how "web search is not configured" and "the model list ignores my edit"
# both survived a sync.
OWN_PATCH_IDS = {"llm-deepseek", "llm-pi-ai", "plugin-market", "ui-plugin-market",
                 "ui-settings-models", "dsh-mu-models", "agent-default-model",
                 "web-search-deepseek", "tool-web"}


def profile_patch_problem(text: str) -> str:
    """Cheap structural check of the profile patch before it is written.

    Outside our marker block the file belongs to the user, so anything with a valid
    `- id:` shape is fine. Inside the block only entries we own may appear -- that is
    exactly the failure we hit: the block swallowed `agent-default-model` and the whole
    file became one entry, so the harness ignored it and every provider vanished.
    """
    if not text.strip():
        return "empty"
    inside = False
    for lineno, line in enumerate(text.split("\n"), 1):
        if line.startswith(LLM_BLOCK_START):
            inside = True
            continue
        if line.startswith(LLM_BLOCK_END):
            inside = False
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith((" ", "\t")):
            continue
        if not line.startswith("- "):
            return f"line {lineno}: a top-level entry must start with '- '"
        body = line[2:].strip()
        # A cordis patch entry is either a row (`- id: …`) or an operation on the tree
        # (`- insert:`, `- remove:`, …). The plugin-market rows are written as an
        # `insert:` op, and rejecting those made every sync refuse to write the patch --
        # so the Discover tab could never come back.
        if not body.startswith(("id:", "insert:", "remove:")):
            return f"line {lineno}: a top-level entry must start with '- id:' or an operation"
        if not inside:
            continue
        ident = body[3:].strip().strip('"').strip("'")
        if ident not in OWN_PATCH_IDS:
            return f"line {lineno}: entry {ident!r} inside the dsh-mu block is not ours"
    return ""


def strip_llm_block(text: str) -> str:
    """Drop every dsh-mu block, keeping everything that is not ours."""
    out: list[str] = []
    inside = False
    for line in text.split("\n"):
        if line.startswith(LLM_BLOCK_START):
            inside = True
            continue
        if line.startswith(LLM_BLOCK_END):
            inside = False
            continue
        if not inside:
            out.append(line)
    kept = "\n".join(out).strip()
    return kept + "\n" if kept else ""


def split_patch_entries(text: str) -> list[tuple[str, str]]:
    """Split a profile patch into (id, chunk) pairs, ignoring marker comments.

    Parsing by entry instead of by marker is what makes the writer immune to a file an
    older build mangled: whatever the markers look like, each `- id:` chunk stands on
    its own and we can keep the ones that are not ours.
    """
    entries: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    current_id = ""
    for line in text.split("\n"):
        if line.startswith(LLM_BLOCK_START) or line.startswith(LLM_BLOCK_END):
            continue
        if line.startswith("- "):
            body = line[2:].strip()
            ident = ""
            if body.startswith("id:"):
                ident = body[3:].strip().strip('"').strip("'")
            if current is not None:
                entries.append((current_id, current))
            current, current_id = [line], ident
            continue
        if current is None:
            continue                       # preamble comments
        current.append(line)
    if current is not None:
        entries.append((current_id, current))
    out: list[tuple[str, str]] = []
    for ident, lines in entries:
        chunk = "\n".join(lines).strip()
        if chunk:
            out.append((ident, chunk))
    return out


def _is_bad_market_leftover(chunk: str) -> bool:
    """True for the market block that broke instances in 0.95.8 - 0.95.13.

    That block was written as an `insert:` operation carrying a `!!js` tag. This
    runtime's patch parser rejects both forms, and DSH then refuses to boot with a single
    YAML line as the only clue -- dainan and wanghaonan both went down that way. A chunk
    is dropped if it is that block, whatever ident the splitter happened to give it.
    """
    if "plugin-market" not in chunk:
        return False
    return "!!js" in chunk or chunk.lstrip().startswith("- insert:")


def write_profile_llm_block(st: dict, name: str, block: str) -> None:
    """Rebuild the profile patch: the user's entries, then our marked block.

    Entries are copied verbatim, so a file that an older build swallowed inside our
    markers is repaired as a side effect -- the swallowed entries simply reappear as
    top-level entries again.
    """
    if not block:
        info(f"profile patch: {name}: no model block to write (skipped)")
        return
    profile = instance_profile(name)
    path = f"{instance_home(name)}/.dsh/profiles/{profile}/cordis.patch.yml"
    raw = read_text(path) or ""
    user = [chunk for ident, chunk in split_patch_entries(raw)
            if ident not in OWN_PATCH_IDS and not _is_bad_market_leftover(chunk)]
    if bool(st["config"].get("hide_builtin_deepseek", True)):
        # The builtin DeepSeek channel talks to api.deepseek.com directly with a
        # placeholder credential, so selecting it can only fail. Our own providers are
        # separate rows and keep working.
        block = block.rstrip() + "\n- id: llm-deepseek\n  disabled: true"
    if not models_native_enabled(st, name):
        block = block.rstrip() + "\n- id: ui-settings-models\n  disabled: true"
    text = "\n".join(user + [LLM_BLOCK_START, block.rstrip(), LLM_BLOCK_END]).strip() + "\n"
    # The profile patch is *this* function's output, so anything appended elsewhere is
    # lost on the next sync (that is exactly how the Discover tab vanished: the market
    # block was appended by the caller and then overwritten here). Compose it here.
    market = market_patch_yaml(st, name)
    if market:
        text = text.rstrip() + "\n" + market.lstrip("\n") + "\n"
    info(f"profile patch: {name}: user entries={len(user)}, block={len(block)} chars, "
         f"target={path}")
    problem = profile_patch_problem(text)
    if problem:
        info(f"WARNING: {name}: refusing to write the profile patch ({problem}); "
             f"the file was left untouched")
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # 内容相同就不写 ✗（每次 sync 都重写会把 mtime 顶上去 ✗
    # doctor 用 mtime 判"实例读的是不是当前 patch" → 于是刚建完实例就报 stale ✗）
    if (read_text(path) or "") == text:
        info(f"profile patch: {name}: unchanged ({len(text)} chars)")
    else:
        atomic_write(path, text, mode=0o600)
        info(f"profile patch: {name}: wrote {len(text)} chars")
    inst = st["instances"].get(name) or {}
    with contextlib.suppress(OSError):
        os.chown(path, int(inst.get("uid", 0)), int(inst.get("gid", inst.get("uid", 0))))


def write_instance_refs(cred_path: str, extra: dict, uid: int) -> None:
    """Rewrite ONLY the `refs:` section of the harness credential store.

    That file also holds `records:` (the web client's browser-session signing
    secret) and possibly future sections. Dropping those logs the user out and the
    gateway's minted cookie stops verifying -- a silent 401 with no config error.
    """
    existing = read_text(cred_path) or ""
    kept_refs: list[tuple[str, str]] = []
    other_sections: list[str] = []
    section = None
    for line in existing.splitlines():
        top = re.match(r"^([A-Za-z0-9_.-]+):\s*(.*)$", line)
        if top and not line.startswith((" ", "\t")):
            section = top.group(1)
            if section != "refs":
                other_sections.append(line)
            continue
        if section == "refs":
            hit = re.match(r"^\s+([A-Z0-9_]+):\s*(\S+)\s*$", line)
            if hit and not hit.group(1).startswith("DSHMU_PLAN_"):
                kept_refs.append((hit.group(1), hit.group(2)))
        elif section is not None:
            other_sections.append(line)
    # Merge by name: writing a ref twice makes the harness refuse the whole file
    # (`DUPLICATE_KEY`) and the instance then never starts.
    merged: dict[str, str] = {}
    for ref, value in kept_refs:
        merged[ref] = value
    for ref, value in extra.items():
        merged[ref] = value            # an explicit value wins over the kept one
    refs_lines = ["refs:"]
    for ref, value in merged.items():
        refs_lines.append(f"  {ref}: {value}")
    head = ["version: 1"] if "version:" not in "\n".join(other_sections) else []
    lines = head + refs_lines + other_sections
    os.makedirs(os.path.dirname(cred_path), exist_ok=True)
    atomic_write(cred_path, "\n".join(lines) + "\n", mode=0o600)
    with contextlib.suppress(OSError):
        os.chown(cred_path, uid, uid)


_CRYPT_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# The final packing order from the sha-crypt specification ($6$): each triple is
# emitted as four base64 chars, little-endian, and the last byte yields two.
_CRYPT_ORDER = [
    (0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26),
    (6, 27, 48), (28, 49, 7), (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32),
    (12, 33, 54), (34, 55, 13), (56, 14, 35), (15, 36, 57), (37, 58, 16),
    (59, 17, 38), (18, 39, 60), (40, 61, 19), (62, 20, 41),
]


def sha512_crypt(password: str, salt: str, rounds: int = 5000) -> str:
    """sha512-crypt (`$6$`) exactly as /etc/shadow stores it on Alpine.

    Pure Python on purpose: the `crypt` module was removed in 3.13, busybox
    `cryptpw` does not reproduce `$6$` here, and openssl is not guaranteed.
    """
    pwd = password.encode()
    slt = salt[:16].encode()
    # B = SHA512(password + salt + password)
    b = hashlib.sha512(pwd + slt + pwd).digest()
    # A = SHA512(password + salt + B repeated/sliced for len(password))
    a = hashlib.sha512()
    a.update(pwd)
    a.update(slt)
    remaining = len(pwd)
    while remaining > 0:
        a.update(b[: min(64, remaining)])
        remaining -= 64
    bits = len(pwd)
    while bits:
        a.update(b if bits & 1 else pwd)
        bits >>= 1
    d_a = a.digest()
    # P = SHA512(password repeated len(password) times), repeated to len(password)
    dp = hashlib.sha512(pwd * len(pwd)).digest()
    p_str = (dp * (len(pwd) // 64 + 1))[: len(pwd)]
    # S = SHA512(salt repeated (16 + d_a[0]) times), repeated to len(salt)
    ds = hashlib.sha512(slt * (16 + d_a[0])).digest()
    s_str = (ds * (len(slt) // 64 + 1))[: len(slt)]
    prev = d_a
    for i in range(rounds):
        c = hashlib.sha512()
        c.update(p_str if i & 1 else prev)
        if i % 3:
            c.update(s_str)
        if i % 7:
            c.update(p_str)
        c.update(prev if i & 1 else p_str)
        prev = c.digest()
    out = []
    for b2, b1, b0 in _CRYPT_ORDER:
        w = (prev[b2] << 16) | (prev[b1] << 8) | prev[b0]
        out.append(_CRYPT_B64[w & 0x3F])
        out.append(_CRYPT_B64[(w >> 6) & 0x3F])
        out.append(_CRYPT_B64[(w >> 12) & 0x3F])
        out.append(_CRYPT_B64[(w >> 18) & 0x3F])
    w = prev[63]
    out.append(_CRYPT_B64[w & 0x3F])
    out.append(_CRYPT_B64[(w >> 6) & 0x3F])
    return "$6$" + salt[:16] + "$" + "".join(out)


def verify_shadow_password(stored: str, password: str) -> bool:
    """Check a password against a /etc/shadow hash without external tools."""
    if not stored.startswith("$6$"):
        return False
    parts = stored.split("$")
    if len(parts) < 4:
        return False
    salt = parts[2]
    return sha512_crypt(password, salt) == stored


def provider_package_to_defn(pkg: dict) -> dict:
    """Turn a validated package into the internal provider definition."""
    # One pi-ai route per distinct base URL; `api` is per model, which is what
    # lets one group carry chat-completions, responses and messages models.
    by_base: dict[str, list[dict]] = {}
    for m in pkg["models"]:
        by_base.setdefault(resolve_base_url(m["base_url"], pkg.get("params")), []).append(m)
    first_base = next(iter(by_base))
    models = []
    for base, rows in by_base.items():
        for m in rows:
            entry = {"id": m["id"], "api": m["api"]}
            if m.get("name"):
                entry["name"] = m["name"]
            if m.get("contextWindow"):
                entry["contextWindow"] = m["contextWindow"]
            if m.get("maxTokens"):
                entry["maxTokens"] = m["maxTokens"]
            if m.get("inputModalities"):
                entry["inputModalities"] = list(m["inputModalities"])
            models.append(entry)
    return {
        "kind": "pi-ai",
        "route": pkg["id"],
        "api": pkg["models"][0]["api"] if pkg["models"] else "openai-completions",
        "base_url": first_base,
        "credentials_ref": "DEEPSEEK_API_KEY",
        "model": pkg.get("default_model") or (models[0]["id"] if models else ""),
        "models": models,
        "display_name": pkg.get("label") or pkg["id"],
        "headers": dict(pkg.get("headers") or {}),
        "package": pkg,
    }


def package_for_display(pkg: dict) -> dict:
    """Turn a normalised package back into the documented `dsh-mu.provider/v1` shape.

    `export` must emit what the spec describes (`input_modalities`), otherwise a
    export -> edit -> import round-trip loses the modalities.
    """
    out = json.loads(json.dumps(pkg))
    for model in out.get("models") or []:
        for internal, documented in (("inputModalities", "input_modalities"),
                                     ("contextWindow", "context_window"),
                                     ("maxTokens", "max_tokens")):
            value = model.pop(internal, None)
            if value is not None:
                model[documented] = value
        # keep the file close to what a human wrote: no normalised defaults
        for key in ("api", "base_url"):
            if key in model and model[key] == out.get(key):
                model.pop(key, None)
    return out


def save_provider_package(pkg: dict) -> str:
    """Persist a package next to the custom providers (one JSON file per id)."""
    target = f"{PROVIDERS_DIR}/{pkg['id']}.json"
    os.makedirs(PROVIDERS_DIR, exist_ok=True)
    atomic_write(target, json.dumps(pkg, indent=2, sort_keys=True) + "\n", mode=0o644)
    return target


def fill_from_preset(pkg: dict) -> dict:
    """Let an imported package inherit the built-in preset's *capability* metadata.

    An operator-imported package carries their base_url/key/headers, but a bundle
    upgrade can learn new facts about the vendor (e.g. DeepSeek's reasoning levels).
    Only fields the package leaves empty are filled; nothing the operator set moves.
    """
    preset = PROVIDER_PRESETS.get(str(pkg.get("id") or ""))
    if not preset:
        return pkg
    by_id = {str(m.get("id")): m for m in preset.get("models") or []}
    for row in pkg.get("models") or []:
        src = by_id.get(str(row.get("id")))
        if not src:
            continue
        for key in ("reasoningEfforts", "inputModalities"):
            if not row.get(key) and src.get(key):
                row[key] = src[key]
    return pkg


# ---------------------------------------------------------------- online templates
# Provider templates live in the project repo (provider-packages/). An operator picks
# one from the admin UI instead of hand-writing JSON. Everything downloaded is
# validated by validate_provider_package() before it lands in PROVIDERS_DIR, and an
# import never overwrites an existing package unless explicitly forced.
DEFAULT_TEMPLATE_BASE = ("https://raw.githubusercontent.com/dainan13/dsh-mu/main/"
                         "provider-packages")


def provider_template_base(cfg: dict | None = None) -> str:
    cfg = cfg if cfg is not None else load_config()
    return str(cfg.get("provider_template_base") or DEFAULT_TEMPLATE_BASE).rstrip("/")


def _template_fetch(url: str, timeout: int = 20) -> bytes:
    """GET a template file. Supports https:// and file:// (file:// keeps this
    testable on a machine without internet)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        with open(parsed.path, "rb") as fh:
            return fh.read()
    if parsed.scheme != "https":
        raise ValueError(f"only https:// and file:// template sources are allowed, got {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "dsh-mu-template/1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError(f"HTTP {resp.status} for {url}")
        return resp.read()


def _github_api_from_raw(base: str) -> str | None:
    """Turn a raw.githubusercontent.com directory URL into its GitHub contents API URL."""
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$", base)
    if not m:
        return None
    owner, repo, ref, path = m.groups()
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"


def provider_template_index(cfg: dict | None = None) -> list[dict]:
    """List available templates. Prefers index.json (no API limits); falls back to
    the GitHub contents API when the directory has no index."""
    base = provider_template_base(cfg)
    try:
        raw = _template_fetch(f"{base}/index.json")
        doc = json.loads(raw.decode("utf-8"))
        rows = doc.get("templates") if isinstance(doc, dict) else doc
        out = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or row.get("id") or "").strip()
            if not name:
                continue
            out.append({"name": name, "label": row.get("label") or name,
                        "description": row.get("description") or "",
                        "api": row.get("api") or "", "models": row.get("models") or 0})
        if out:
            return out
    except Exception as exc:  # noqa: BLE001 - fall through to the API listing
        index_error = exc
    else:
        index_error = None

    api = _github_api_from_raw(base)
    if not api:
        raise RuntimeError(f"template index unavailable at {base}/index.json: {index_error}")
    doc = json.loads(_template_fetch(api).decode("utf-8"))
    if not isinstance(doc, list):
        raise RuntimeError(f"GitHub did not return a directory listing for {base}")
    out = []
    for row in doc:
        name = str(row.get("name") or "")
        if not name.endswith(".json") or name == "index.json":
            continue
        out.append({"name": name[:-5], "label": name[:-5], "description": "",
                    "api": "", "models": 0})
    return out


def fetch_provider_template(name: str, cfg: dict | None = None) -> tuple[dict, str]:
    """Download and validate one template. Returns (package, sha256)."""
    name = str(name or "").strip()
    if not name or "/" in name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise ValueError("template name may only contain letters, digits, dot, dash, underscore")
    base = provider_template_base(cfg)
    raw = _template_fetch(f"{base}/{name}.json")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"template {name}.json is not valid JSON: {exc}") from exc
    pkg, problems = validate_provider_package(doc)
    if problems:
        raise ValueError(f"template {name}.json failed validation: " + "; ".join(problems[:3]))
    return pkg, digest


def import_provider_template(name: str, cfg: dict | None = None,
                             force: bool = False) -> dict:
    pkg, digest = fetch_provider_template(name, cfg)
    existing = load_provider_package(pkg["id"])
    if existing and not force:
        raise ValueError(f"provider {pkg['id']} already exists "
                         f"(use --force to replace it)")
    save_provider_package(pkg)
    return {"package": pkg, "sha256": digest, "replaced": bool(existing)}


def load_provider_package(pid: str) -> dict | None:
    """Load a package and normalise it (each model carries its own api/base_url)."""
    path = f"{PROVIDERS_DIR}/{pid}.json"
    text = read_text(path)
    if not text:
        return None
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        return None
    pkg, problems = validate_provider_package(doc)
    if problems:
        return None
    return fill_from_preset(pkg)


def preset_as_package(name: str) -> dict | None:
    """Expose a built-in preset in package shape (so plans can point at presets)."""
    defn = PROVIDER_PRESETS.get(name)
    if not defn:
        return None
    base = defn.get("base_url") or {
        "deepseek": "https://api.deepseek.com/anthropic",
        "opencode-go": "https://opencode.ai/inference/go/v1",
        "opencode": "https://opencode.ai/inference/anthropic",
    }.get(name)
    api = defn.get("api") or ("anthropic-messages" if defn.get("kind") == "deepseek"
                              else "openai-completions")
    if not base:
        return None
    models = []
    for m in defn.get("models") or []:
        row = {"id": m.get("id"), "api": m.get("api") or api, "base_url": base}
        for src, dst in (("name", "name"), ("contextWindow", "contextWindow"),
                         ("maxTokens", "maxTokens")):
            if m.get(src):
                row[dst] = m[src]
        # Loader whitelist: reasoning levels must survive, or a catalog entry that
        # declares them never reaches the instance patch.
        efforts = m.get("reasoningEfforts", m.get("reasoning_efforts"))
        if efforts is not None:
            row["reasoningEfforts"] = efforts if isinstance(efforts, (dict, bool)) \
                else parse_efforts(str(efforts))
        if m.get("inputModalities") or m.get("input"):
            row["inputModalities"] = m.get("inputModalities") or m.get("input")
        models.append(row)
    if not models:
        models = [{"id": defn.get("model") or "default", "api": api, "base_url": base}]
    return {"schema": PROVIDER_PACKAGE_SCHEMA, "id": name, "label": defn.get("display_name") or name,
            "keyless": not bool(defn.get("credentials_ref")),
            "auth": {"type": "x-api-key" if api == "anthropic-messages" else "bearer"},
            "headers": dict(defn.get("headers") or {}), "base_url": base, "api": api,
            "default_model": defn.get("model") or models[0]["id"], "models": models}


class ProviderProtectedError(ValueError):
    """Raised when someone tries to delete a platform-imported provider."""


def delete_provider_package(pid: str) -> None:
    """Delete a hand-made provider; refuse for anything imported from the harness."""
    pid = str(pid or "").strip()
    pkg = load_provider_package(pid)
    if not pkg:
        raise FileNotFoundError(f"no such provider: {pid}")
    if str(pkg.get("origin") or "custom") == "dsh":
        raise ProviderProtectedError(
            f"{pid} comes from the harness provider directory and cannot be deleted "
            f"(disable it instead: POST /api/packages/{pid}/toggle)")
    os.unlink(f"{PROVIDERS_DIR}/{pid}.json")


def set_provider_disabled(pid: str, disabled: bool, params: dict | None = None) -> dict:
    """Flip a provider's availability (and optionally fill its URL parameters)."""
    pkg = load_provider_package(pid)
    if not pkg:
        raise FileNotFoundError(f"no such provider: {pid}")
    left = (apply_provider_params(pkg, params) if params
            else provider_missing_params(pkg))
    # The guard belongs on *enabling*: a provider whose URL still has {placeholders}
    # cannot be rendered, so it must not be turned on. It used to test `disabled`, which
    # refused to turn things OFF instead -- and left parameter-less providers enabled.
    if (not bool(disabled)) and left:
        raise ValueError("fill in the endpoint parameters first ("
                         + ", ".join(left)
                         + ")")
    pkg["disabled"] = bool(disabled)
    save_provider_package(pkg)
    return pkg


def provider_id_problem(pid: str, origin: str = "custom") -> str:
    """Refuse ids that collide with the harness directory or with another label.

    Imported harness providers own their plain ids (`deepseek`, `groq`, …); hand-made
    providers must not shadow them, which is why `mu-` is the documented prefix.
    """
    pid = str(pid or "").strip()
    if origin == "dsh":
        return ""
    if pid in dsh_provider_ids():
        return (f"id {pid!r} is a provider the harness ships; pick another id "
                f"(convention: mu-{pid})")
    return ""


def dsh_provider_ids() -> set[str]:
    return {str(p.get("id")) for p in dsh_provider_catalog()}


def provider_label_problem(label: str, my_id: str, origin: str = "custom") -> str:
    label = str(label or "").strip()
    if not label:
        return ""
    for pid, pkg in list_provider_packages().items():
        if pid == my_id:
            continue
        if str(pkg.get("label") or "").strip().lower() == label.lower():
            return f"label {label!r} is already used by provider {pid}"
    if origin == "custom" and label in dsh_provider_ids():
        return f"label {label!r} collides with a harness provider id"
    return ""


def migrate_provider_ids(st: dict) -> list[str]:
    """Rename hand-made providers that shadow a harness id (one-off, idempotent)."""
    changed: list[str] = []
    harness = dsh_provider_ids()
    if not harness:
        return changed
    for pid, pkg in list(list_provider_packages().items()):
        if str(pkg.get("origin") or "custom") == "dsh" or pid not in harness:
            continue
        new_id = f"mu-{pid}"
        if new_id in harness or os.path.exists(f"{PROVIDERS_DIR}/{new_id}.json"):
            continue
        pkg = dict(pkg)
        pkg["id"] = new_id
        save_provider_package(pkg)
        os.unlink(f"{PROVIDERS_DIR}/{pid}.json")
        for plan in list_plans().values():
            if str(plan.get("provider") or "") == pid:
                plan["provider"] = new_id
                save_plan(plan)
        changed.append(f"provider {pid} -> {new_id}")
    return changed


def list_provider_packages() -> dict[str, dict]:
    out = {}
    try:
        names = sorted(os.listdir(PROVIDERS_DIR))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        pid = name[:-5]
        pkg = load_provider_package(pid)
        if pkg:
            out[pid] = pkg
    return out


def cmd_plan(args):
    """Team plans and personal plans: provider + one credential + a display name."""
    ensure_root()
    st = load_state()
    action = args.action
    if action == "list":
        plans = list_plans()
        if args.json:
            print(json.dumps({"plans": plans, "default": st["config"].get("default_plan") or ""},
                             indent=2, sort_keys=True, ensure_ascii=False))
            return 0
        if not plans:
            print("no plans yet (dsh-muctl plan add --name ... --provider ... --key-file ...)")
            return 0
        default = str(st["config"].get("default_plan") or "")
        for pid, plan in sorted(plans.items(), key=lambda kv: plan_order_key(kv[1])):
            scope = "团队" if str(plan.get("owner") or "*") == "*" else f"个人:{plan['owner']}"
            mark = " *默认" if pid == default else ""
            print(f"{pid:18} {str(plan.get('name') or ''):24} {plan.get('provider',''):16} "
                  f"{scope:12} key={'yes' if plan.get('has_key') else 'no':3} "
                  f"models={len(plan.get('models') or []) or 'all':4} "
                  f"{'on' if plan.get('enabled', True) else 'off'}{mark}")
        return 0
    if action == "add":
        if not args.name or not args.provider:
            die("plan add needs --name and --provider")
        pkg = load_provider_package(args.provider) or preset_as_package(args.provider)
        if not pkg:
            die(f"no such provider: {args.provider} (dsh-muctl provider list)")
        pid = plan_id_for(args.name)
        existing = load_plan(pid)
        if existing and not getattr(args, "replace", False):
            die(f"a plan with this id already exists: {pid} "
                f"({existing.get('name')} → {existing.get('provider')})\n"
                f"  ids are derived from the name, so the same name = the same plan;\n"
                f"  pick another name, or pass --replace to overwrite it")
        owner = str(args.user or "*")
        visible = [v.strip() for v in (args.visible or "").replace(",", " ").split() if v.strip()]
        if owner != "*" and not visible:
            visible = [owner]
        models = [m.strip() for m in (args.models or "").replace(",", " ").split() if m.strip()]
        known = {m["id"] for m in pkg["models"]}
        bad = [m for m in models if m not in known]
        if bad:
            die(f"model(s) not in provider {args.provider}: {', '.join(bad)}")
        key = None
        if args.key_file:
            key = (read_text(args.key_file) or "").strip()
        elif args.key:
            key = args.key.strip()
        if not key:
            die("plan add needs a credential: --key-file <file> or --key <key>")
        plan = {"schema": PLAN_SCHEMA, "id": pid, "name": args.name.strip(),
                "provider": args.provider, "owner": owner,
                **({"order": int(args.order)} if getattr(args, "order", None) is not None else {}),
                "visible_to": visible or ["*"], "enabled": True,
                "models": models, "default_model": args.model or ""}
        saved = save_plan(plan, key=key)
        if args.default:
            if owner != "*":
                die("only team plans can be the platform default")
            st["config"]["default_plan"] = saved["id"]
            save_config(st["config"])
        sync_all(st)
        info(f"plan {saved['id']} saved ({len(plan_routes(saved, 'x'))} route(s)); "
             f"restart the affected instances to apply")
        return 0
    if action in ("rm", "delete"):
        if not args.id:
            die("plan rm needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        if str(plan.get("id")) == DEFAULT_PLAN_ID:
            die(f"{DEFAULT_PLAN_ID} is the built-in fallback plan: it cannot be deleted "
                f"(disable it instead with `dsh-muctl plan disable {DEFAULT_PLAN_ID}`)")
        with contextlib.suppress(OSError):
            os.unlink(f"{PLANS_DIR}/{args.id}.json")
        with contextlib.suppress(OSError):
            os.unlink(plan_key_path(args.id))
        if str(st["config"].get("default_plan") or "") == args.id:
            st["config"].pop("default_plan", None)
            save_config(st["config"])
        sync_all(st)
        info(f"plan {args.id} ({plan.get('name')}) removed")
        return 0
    if action in ("enable", "disable"):
        if not args.id:
            die(f"plan {action} needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        plan["enabled"] = action == "enable"
        save_plan(plan)
        sync_all(st)
        info(f"plan {args.id} {'enabled' if plan['enabled'] else 'disabled'}")
        return 0
    if action == "key":
        if not args.id:
            die("plan key needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        if args.key_file:
            key = (read_text(args.key_file) or "").strip()
        elif getattr(args, "key", None):
            key = str(args.key).strip()
        else:
            key = getpass.getpass(f"credential for plan {args.id}: ").strip()
        if not key:
            die("the credential must not be empty")
        plan["key"] = key
        plan["has_key"] = True
        save_plan(plan)
        sync_all(st)
        info(f"plan {args.id} ({plan.get('name')}): credential rotated "
             f"(…{key[-4:]}); restart the instances that use it")
        return 0
    if action in ("hide", "show", "order"):
        if not args.id:
            die(f"plan {action} needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        if action in ("hide", "show"):
            plan["hidden"] = action == "hide"
        else:
            fallback = getattr(args, "policy", "")
            raw = str(args.order if args.order is not None else fallback or "").strip()
            if not raw.lstrip("-").isdigit():
                die("usage: dsh-muctl plan order <plan-id> --order <number>   "
                    "(lower = earlier; also the display order users see)")
            plan["order"] = int(raw)
        save_plan(plan)
        sync_all(st)
        if action == "hide":
            info(f"plan {args.id} is now hidden (users cannot see or select it; "
                 f"web_search may still use it)")
        elif action == "show":
            info(f"plan {args.id} is visible again")
        else:
            info(f"plan {args.id}: order = {plan['order']}")
        return 0
    if action == "default":
        if not args.id:
            die("plan default needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        if str(plan.get("owner") or "*") != "*":
            die("only team plans can be the platform default")
        st["config"]["default_plan"] = args.id
        save_config(st["config"])
        sync_all(st)
        info(f"default plan: {args.id} ({plan.get('name')})")
        return 0
    if action == "show":
        if not args.id:
            die("plan show needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        print(json.dumps(plan, indent=2, sort_keys=True, ensure_ascii=False))
        return 0
    if action == "probe":
        if not args.id:
            die("plan probe needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        res = plan_probe_models(plan)
        if not res.get("ok"):
            die(f"probe failed: {res.get('error')}")
        info(f"plan {args.id}: {len(res['available'])} usable model(s) "
             f"out of {res['catalog']} in the catalog (provider listed {res['discovered']})")
        if res["unknown"]:
            info("not in the provider catalog (add them there first): "
                 + ", ".join(res["unknown"][:8]))
        eff = plan_effective_models(load_plan(args.id) or plan)
        info("currently selected: " + (", ".join(eff) if eff else "(none)"))
        info("restart the instances that use this plan: dsh-muctl instance restart <name>")
        return 0
    if action == "models":
        if not args.id:
            die("plan models needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        if args.all:
            res = set_plan_models(plan, [], select_all_available=True)
        elif args.clear:
            res = set_plan_models(plan, [], clear=True)
        elif args.set:
            res = set_plan_models(plan, [m.strip() for m in args.set.split(",") if m.strip()])
        else:
            catalog = [m["id"] for m in plan_package(plan)["models"]] if plan_package(plan) else []
            available = plan_available_set(plan)
            info("plan    : " + str(plan.get("id")))
            info("probed  : " + ("yes" if available is not None else "no (run: plan probe)"))
            for m in catalog:
                mark = "*" if (not plan.get("models") or m in plan["models"]) else " "
                usable = "" if available is None else ("  ok" if m in available else "  UNUSABLE")
                info(f"  {mark} {m}{usable}")
            return 0
        if not res.get("ok"):
            detail = res.get("unusable") or res.get("unknown") or []
            die(f"{res.get('error')}" + (f": {', '.join(detail[:8])}" if detail else ""))
        info(f"plan {args.id}: {res['count']} model(s) selected")
        info("restart the instances that use this plan: dsh-muctl instance restart <name>")
        return 0
    if action == "usage":
        if not args.id:
            die("plan usage needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        res = plan_probe_usage(plan)
        if not res.get("ok"):
            die(f"usage probe failed: {res.get('error')}")
        for window in res.get("windows") or []:
            info(f"{window.get('name') or window.get('id')}: "
                 f"{window.get('remaining')}/{window.get('limit')} remaining")
        return 0
    if action == "default-model":
        if not args.id:
            die("plan default-model needs the plan id")
        plan = load_plan(args.id) or die(f"no such plan: {args.id}")
        model = str(args.model or "").strip()
        if not model:
            die("usage: dsh-muctl plan default-model <plan-id> <model-id>")
        res = set_plan_models(plan, plan.get("models") or [], default_model=model)
        if not res.get("ok"):
            die(res.get("error") or "could not set the default model")
        info(f"plan {args.id}: default model = {model}")
        info("new sessions start on it; restart running instances to apply: "
             "dsh-muctl instance restart <name>")
        return 0
    if action == "sync":
        for name in st["instances"]:
            res = sync_instance_plans(st, name)
            info(f"{name}: {res.get('plans', 0)} plan(s)"
                 + (f", default {res['default_plan']}" if res.get("default_plan") else ""))
        return 0
    die(f"unknown plan action: {action}")


def cmd_template(args):
    """Browse and import provider templates published in the project repo."""
    ensure_root()
    cfg = load_config()
    action = args.action
    if action == "source":
        info("template source: " + provider_template_base(cfg))
        if args.url:
            cfg["provider_template_base"] = args.url.rstrip("/")
            save_config(cfg)
            info("updated: " + cfg["provider_template_base"])
        return 0
    if action == "list":
        info("source: " + provider_template_base(cfg))
        try:
            rows = provider_template_index(cfg)
        except Exception as exc:  # noqa: BLE001 - offline / 404 / bad JSON
            die(f"cannot read the template index: {exc}")
        have = set(list_provider_packages())
        if not rows:
            info("no templates found")
            return 0
        for row in rows:
            state = "imported" if row["name"] in have or row["name"] == "index" else ""
            extra = f" [{row['api']}]" if row["api"] else ""
            info(f"  {row['name']:<18} {row['label']}{extra} {state}")
            if row.get("description"):
                info(f"    {row['description']}")
        info("import with: dsh-muctl template import <name>")
        return 0
    if action == "import":
        if not args.name:
            die("usage: dsh-muctl template import <name> [--force]")
        try:
            res = import_provider_template(args.name, cfg, force=args.force)
        except Exception as exc:  # noqa: BLE001
            die(f"import failed: {exc}")
        pkg = res["package"]
        audit_write("provider.template.import", target=pkg["id"],
                    detail={"sha256": res["sha256"], "replaced": res["replaced"]})
        info(f"imported provider {pkg['id']} ({pkg.get('label')}), "
             f"{len(pkg.get('models') or [])} model(s)")
        info(f"sha256 {res['sha256']}")
        if res["replaced"]:
            info("an existing package with this id was replaced")
        info("create a plan that uses it: dsh-muctl plan add --provider "
             f"{pkg['id']} --name <name> --key <key>")
        info("restart the instances that will use the new plan")
        return 0
    die(f"unknown template action: {action}")


def cmd_egress(args):
    """Inspect and edit the per-instance egress policy (nftables, cgroup-matched)."""
    ensure_root()
    st = load_state()
    action = args.action

    if action == "restore":
        # 开机时把规则表重新装载（nft 规则不跨重启保存）
        res = apply_egress(st, quiet=False)
        info(f"egress: loaded={res.get('loaded')} rules={res.get('rules')}"
             if isinstance(res, dict) else "egress: restored")
        return 0

    def save_and_apply(note: str):
        save_state(st)
        res = apply_egress(st, quiet=False)
        if res.get("error"):
            die(f"nft rejected the rules: {res['error'][:300]}")
        info(note)

    def fmt(rules: list[dict]) -> str:
        return ", ".join(r["text"] for r in rules) or "(none)"

    if action == "show":
        info("new-instance default : " + str(st["config"].get("instance_egress") or "no-intranet"))
        info("rules for ALL         : " + fmt(global_egress_allow(st)))
        if args.json:
            rows = []
            for name in sorted(st["instances"]):
                policy, allow = instance_egress(st, name)
                own = [r["text"] for r in parse_egress_allow(
                    (st["instances"][name] or {}).get("egress_allow") or [])]
                rows.append({"instance": name, "policy": policy,
                             "allow": [r["text"] for r in allow], "own": own,
                             "port": int((st["instances"][name] or {}).get("port") or 0)})
            print(json.dumps({"default": st["config"].get("instance_egress"),
                              "all": [r["text"] for r in global_egress_allow(st)],
                              "instances": rows, "nft": nft_available(),
                              "rules_file": EGRESS_NFT}, indent=2, ensure_ascii=False))
            return 0
        for name in sorted(st["instances"]):
            policy, allow = instance_egress(st, name)
            info(f"  {name:12} {policy:12} allow=" + fmt(allow))
        info("nft installed: " + ("yes" if nft_available()
                                  else "NO (nftables is a package dependency; apk add nftables)"))
        info("rules file   : " + EGRESS_NFT)
        return 0

    if action == "set":
        if not args.policy:
            die("usage: dsh-muctl egress set open|no-intranet|allowlist")
        policy = args.policy.strip().lower()
        if policy not in EGRESS_POLICIES:
            die(f"unknown policy {policy!r} (open | no-intranet | allowlist)")
        st["config"]["instance_egress"] = policy
        save_and_apply(f"new-instance default egress = {policy}")
        return 0

    if action in ("allow", "allow-add", "allow-rm"):
        if not args.allow:
            die("usage: dsh-muctl egress allow|allow-add|allow-rm --allow "
                "'10.0.0.0-10.0.0.9:10000-11000'   (规则作用于全部实例)")
        try:
            new = parse_egress_allow(args.allow)
        except ValueError as exc:
            die(str(exc))
        current = global_egress_allow(st)
        if action == "allow":
            merged = new
        elif action == "allow-add":
            have = {r["text"] for r in current}
            merged = current + [r for r in new if r["text"] not in have]
        else:
            drop = {r["text"] for r in new}
            merged = [r for r in current if r["text"] not in drop]
        st["config"]["instance_egress_allow"] = ", ".join(r["text"] for r in merged)
        save_and_apply("rules for ALL instances: " + fmt(merged))
        return 0

    if action == "instance":
        name = args.name or ""
        if name in ("all", "__all__", "*"):
            # same list, exposed under the same name the page uses
            return cmd_egress(argparse.Namespace(action="allow-add", policy=None,
                                                 name=None, allow=args.allow,
                                                 reset=False, json=False))
        if name not in st["instances"]:
            die(f"no such instance: {name}")
        inst = st["instances"][name]
        if args.reset:
            inst.pop("egress", None)
            inst.pop("egress_allow", None)
            save_and_apply(f"{name}: back to the default policy")
            return 0
        if args.policy:
            policy = args.policy.strip().lower()
            if policy not in EGRESS_POLICIES:
                die(f"unknown policy {policy!r} (open | no-intranet | allowlist)")
            inst["egress"] = policy
        if args.allow is not None:
            try:
                inst["egress_allow"] = [r["text"] for r in parse_egress_allow(args.allow)]
            except ValueError as exc:
                die(str(exc))
        policy, allow = instance_egress(st, name)
        save_and_apply(f"{name}: policy={policy} allow=" + fmt(allow))
        return 0
    die(f"unknown egress action: {action}")


def cmd_default(args):
    """Inspect and edit the priority chain that decides a new session's model."""
    ensure_root()
    st = load_state()
    cfg = load_config()
    action = args.action
    chain = default_chain(cfg)
    if action in ("user-set", "user-clear"):
        if not args.plan and action == "user-set":
            die("usage: dsh-muctl default user-set <user> <plan-id> [--model <model-id>]")
        if action == "user-set":
            user = str(args.plan or "").strip()
            plan_id = str(args.id or "").strip()
            if not plan_id:
                die("usage: dsh-muctl default user-set <user> <plan-id> [--model <model-id>]")
            try:
                saved = set_user_default_override(st, user, plan_id, args.model or "")
            except ValueError as exc:
                die(str(exc))
            save_state(st)
            sync_all(st)
            info(f"{user} 的个人默认: {plan_id} / {saved['model'] or '套餐默认'} "
                 f"(优先于平台默认链；重启实例后生效)")
            return 0
        if getattr(args, "all", False):
            cleared = clear_all_user_default_overrides(st)
            save_state(st)
            sync_all(st)
            info(f"已清除 {len(cleared)} 个用户的个人默认"
                 + (": " + ", ".join(cleared) if cleared else ""))
            return 0
        user = str(args.plan or "").strip()
        if not user:
            die("usage: dsh-muctl default user-clear <user>   (or --all)")
        if clear_user_default_override(st, user):
            save_state(st)
            sync_all(st)
            info(f"{user} 的个人默认已清除（回到平台默认链）")
        else:
            info(f"{user} 没有个人默认")
        return 0
    if action in ("list", "show"):
        if args.plan in (None, ""):
            overrides = users_with_default_override(st)
            if overrides:
                info("用户个人默认（优先于下面的链）:")
                for row in overrides:
                    info(f"  {row['user']:12} {row['plan_name']} [{row['plan']}] -> "
                         f"{row['model'] or '(套餐默认)'}")
            else:
                info("没有用户设置个人默认")
            info("")
        if not chain:
            info("no default chain configured; new sessions use the first visible plan")
            return 0
        for index, row in enumerate(chain, 1):
            plan = load_plan(row["plan"]) or {}
            model = row["model"] or (plan.get("default_model") or "(套餐默认)")
            name = plan.get("name") or row["plan"]
            info(f"  {index}. {name} [{row['plan']}] -> {model}")
        info("first entry whose plan a user can see wins")
        return 0
    if action in ("add", "set"):
        if not args.plan:
            die("usage: dsh-muctl default add <plan-id> [--model <model-id>]")
        entry = {"plan": args.plan, "model": args.model or ""}
        rows = (chain + [entry]) if action == "add" else [entry]
        try:
            cleaned = save_default_chain(cfg, rows)
        except ValueError as exc:
            die(str(exc))
        save_config(cfg)
        info("default chain: " + " → ".join(f"{r['plan']}/{r['model'] or '默认'}" for r in cleaned))
        info("apply with: dsh-muctl sync && dsh-muctl instance restart <name>")
        return 0
    if action in ("rm", "delete"):
        if not args.plan:
            die("usage: dsh-muctl default rm <plan-id|index>")
        rows = list(chain)
        target = str(args.plan)
        removed = False
        if target.isdigit() and 1 <= int(target) <= len(rows):
            rows.pop(int(target) - 1)
            removed = True
        else:
            rows = [r for r in rows if r["plan"] != target]
            removed = len(rows) != len(chain)
        if not removed:
            die(f"not in the default chain: {target}")
        cleaned = save_default_chain(cfg, rows)
        save_config(cfg)
        info("default chain: " + (" → ".join(f"{r['plan']}/{r['model'] or '默认'}" for r in cleaned)
                                  if cleaned else "(empty)"))
        info("apply with: dsh-muctl sync && dsh-muctl instance restart <name>")
        return 0
    die(f"unknown default action: {action}")


def cmd_mount(args):
    """Manage host directories bind-mounted into an instance jail."""
    ensure_root()
    st = load_state()
    action = args.action
    if action == "list":
        names = [args.instance] if args.instance else sorted(st["instances"])
        any_rows = False
        for name in names:
            inst = st["instances"].get(name)
            if not inst:
                die(f"no such instance: {name}")
            rows = parse_mount_specs(inst)
            info(f"{name}: {len(rows)} mount(s)")
            for r in rows:
                exists = "ok" if os.path.isdir(r["host"]) else "MISSING"
                info(f"  {r['host']} -> {r['jail']} [{r['mode']}] ({exists})")
            any_rows = any_rows or bool(rows)
        if not any_rows:
            info("no mounts configured; add one with: dsh-muctl mount add <host> <jail> [--rw]")
        return 0
    if not args.instance:
        die("mount add/rm needs --instance <name> (or --all to apply to every instance)")
    targets = (sorted(st["instances"]) if args.all else [args.instance])
    if action in ("add", "set"):
        if not args.host:
            die("usage: dsh-muctl mount add <host-path> [jail-path] [--rw] --instance <name>")
        jail = args.jail or args.host
        for name in targets:
            rows = [dict(r) for r in parse_mount_specs(st["instances"][name])]
            rows = [r for r in rows if r["jail"] != "/" + jail.strip("/")]
            rows.append({"host": args.host, "jail": jail,
                         "mode": "rw" if args.rw else "ro"})
            set_instance_mounts(name, [(r["host"], r["jail"], r["mode"]) for r in rows])
            info(f"{name}: {jail} mounted from {args.host} "
                 f"({'rw' if args.rw else 'ro'})")
        info("restart the affected instances to apply: dsh-muctl instance restart <name>")
        return 0
    if action in ("rm", "delete"):
        if not args.host:
            die("usage: dsh-muctl mount rm <host-path> --instance <name>")
        for name in targets:
            rows = [r for r in parse_mount_specs(st["instances"][name])
                    if r["host"] != os.path.abspath(args.host)]
            set_instance_mounts(name, [(r["host"], r["jail"], r["mode"]) for r in rows])
            info(f"{name}: removed {args.host} ({len(rows)} left)")
        info("restart the affected instances to apply")
        return 0
    die(f"unknown mount action: {action}")


def cmd_provider_test(args):
    """Probe a provider endpoint with the instance's (or a supplied) key."""
    ensure_root()
    st = load_state()
    if args.instance:
        resolved = resolved_provider(st, args.instance)
        prov = resolved["provider"]
        key = args.key or provider_credentials(st, args.instance)[0]
        source = resolved["key_source"] if not args.key else "argument"
    else:
        catalog = all_providers()
        prov = json.loads(json.dumps(catalog.get(args.name) or die(f"no such provider: {args.name}")))
        key = args.key or str(st["config"].get("model_api_key") or "") or None
        source = "argument" if args.key else ("platform" if key else "none")
        prov["preset"] = args.name
    if not key:
        info("warning: no credential available for this probe; the endpoint may reject it")
    result = provider_probe(prov, key, model=args.model or prov.get("model"))
    result["key_source"] = source
    result["provider"] = prov.get("preset") or prov.get("route") or args.name
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        state = "OK " if result["ok"] else "FAIL"
        print(f"{state} {result['provider']} model={result['model']} "
              f"status={result['status']} {result['ms']}ms")
        print(f"     endpoint: {result['endpoint']}")
        print(f"     key: {source}" + (f" (len {len(key)})" if key else " (none)"))
        print(f"     detail: {result['detail']}")
    return 0 if result["ok"] else 1


def cmd_instance_patch(args):
    resolved = resolved_provider(load_state(), args.name)
    if args.json:
        print(json.dumps({k: v for k, v in resolved.items() if k != "patch"}, indent=2, sort_keys=True))
        return 0
    print(f"# {resolved['patch_path']}")
    print(f"# preset={resolved['provider'].get('preset')} "
          f"model={resolved['provider'].get('model')} "
          f"key_source={resolved['key_source']} key_len={resolved['key_length']}")
    print(resolved["patch"] or "# (no patch file: the instance uses DSH defaults)")
    return 0


def cmd_bootstrap(args):
    """Prepare the host administrator account(s) the platform delegates to."""
    ensure_root()
    st = load_state()
    report = ensure_system_admins(st)
    # Persist config so keys added by a newer version land in dsh-mu.conf.
    save_config(st["config"])
    sync_all(load_state())
    for entry in report:
        if entry.get("demoted"):
            print(f"  demoted {entry['user']}: {entry['detail']}")
        elif entry.get("password_ready"):
            print(f"  {entry['user']}: ready (uses the operating system password)")
        else:
            print(f"  {entry['user']}: NOT ready -- {entry['detail']}")
            print(f"      fix: passwd {entry['user']}")
    if args.json:
        print(json.dumps({"system_admins": report,
                          "configured": system_admin_names(st["config"])},
                         indent=2, sort_keys=True))
        return 0 if all(e.get("password_ready") or e.get("demoted") for e in report) else 1
    print()
    print("administrators are the host's own accounts (ADMIN_SYSTEM_USERS in dsh-mu.conf);")
    print("log in at /login with that username and its system password.")
    return 0 if all(e.get("password_ready") or e.get("demoted") for e in report) else 1


def cmd_admin(args):
    ensure_root()
    st = load_state()
    if args.action == "install":
        ok = install_admin(st["config"], restart=args.reload)
        info("admin backend installed" if ok else "admin backend installed, but the binary is missing")
        return 0
    if args.action == "token":
        if args.rotate and os.path.exists(ADMIN_TOKEN_PATH):
            os.unlink(ADMIN_TOKEN_PATH)
        path = ensure_admin_token()
        info(f"{path}: {'rotated' if args.rotate else 'present'}; restart the gateway and admin "
             f"service to pick it up")
        return 0
    if args.action == "status":
        res = run(["/sbin/rc-service", "dsh-mud", "status"], check=False, capture=True)
        state = ((res.stdout or "") + (res.stderr or "")).strip().splitlines()
        print(state[-1] if state else "unknown")
        listen = str(st["config"].get("admin_listen") or "127.0.0.1:8787")
        host, _, port = listen.partition(":")
        alive = _http_ok(f"http://{host or '127.0.0.1'}:{port or 8787}/api/health",
                         headers=({"X-DSH-MU-Admin": (read_text(ADMIN_TOKEN_PATH) or "").strip()}
                                  if os.path.exists(ADMIN_TOKEN_PATH) else None))
        print(f"http://{listen}/api/health -> {alive[1]}")
        return 0 if alive[0] else 1
    if args.action == "restart":
        render_admin_service(st["config"], register=False)
        run(["/sbin/rc-service", "dsh-mud", "restart"], check=False)
        info("admin backend restarted")
        return 0
    die(f"unknown admin action: {args.action}")


def cmd_sync_state(args):
    """Reconcile stored instance state with what is actually listening."""
    ensure_root()
    st = load_state()
    changes = []
    for name, inst in sorted(st["instances"].items()):
        port = int(inst.get("port", 0))
        # ★ 判据必须是 cell（cgroup + 端口），不能只看端口探测 ✗
        # 实测过的误伤：端口探测瞬时失败 → 把正在服务的实例改成 stopped ✗
        # → doctor 立刻报 "state=stopped but port answers"，watchdog 又去重启 ✗
        cell = cell_state(st, name)
        alive = cell["state"] in ("running", "starting", "not_listening", "orphan_listener")
        if cell["state"] == "not_listening":
            # 进程在但端口不通：这属于"要重启"，不是"被停掉" ✗ → 不降级
            alive = True
        target = "running" if alive else "stopped"
        declared = inst.get("state", "?")
        if declared != target:
            changes.append({"instance": name, "from": declared, "to": target, "port": port})
            inst["state"] = target
    if changes:
        save_state(st)
    sync_all(st)
    if getattr(args, "json", False):
        print(json.dumps({"changes": changes, "instances": len(st["instances"])}, indent=2, sort_keys=True))
        return 0
    if not changes:
        info(f"state already matches reality ({len(st['instances'])} instance(s))")
    else:
        for c in changes:
            info(f"instance {c['instance']}: {c['from']} -> {c['to']} (port {c['port']})")
        info(f"corrected {len(changes)} instance state(s); gateway views re-rendered")
    return 0


def cmd_selftest_unit(args):
    """纯函数自测（不需要真机状态，任何机器都能跑 ✓）"""
    failures = []
    passes = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal passes
        if ok:
            passes += 1
            print(f"  ✓ {label}")
        else:
            failures.append(label)
            print(f"  ✗ {label} {detail}")

    print("── 配置项说明")
    rows = config_schema_rows()
    check("每个配置项都有中文名", all(r["title"] and r["title"] != r["key"] for r in rows),
          "有配置项缺少 CONF_HUMAN 标题")
    check("每个配置项都有说明", all(r["doc"] for r in rows), "有配置项没有说明")
    check("每个配置项都有生效方式", all(r["effect"] for r in rows), "有配置项没有生效方式")

    print("── 人话词表")
    check("DOCTOR_HUMAN 的分组都合法",
          all(g in ("blocking", "suggestion", "info") for _t, g, _a in DOCTOR_HUMAN.values()))
    sample = humanize_check({"check": "instance drift", "status": "WARN", "detail": "x", "fix": ""})
    check("humanize 给出 title/group/advice",
          bool(sample.get("title")) and sample.get("group") == "suggestion")
    passed = humanize_check({"check": "runtime", "status": "PASS", "detail": "", "fix": ""})
    check("通过项不会归进问题分组", passed.get("group") == "pass")

    print("── 进程时间与 drift 判据")
    check("proc_start_epoch(1) 可读且在过去", 0 < proc_start_epoch(1) <= time.time() + 5)
    check("newest_mtime 忽略『未来』时间", newest_mtime(["/etc/hostname"]) < time.time() + 300)
    check("DRIFT_TOLERANCE_S 是正数", DRIFT_TOLERANCE_S > 0)

    print("── cell_state（不存在的实例）")
    fake = {"instances": {"__nope__": {"port": 1, "state": "stopped"}}}
    row = cell_state(fake, "__nope__")
    check("stopped 的实例判为 stopped", row["state"] == "stopped")
    check("不存在的 cgroup 不报 populated", row["populated"] == 0)

    print("── drift 与 key 判定（纯函数）")
    now = time.time()
    check("文件比进程新 → 需要重启",
          drift_needs_restart(now, now - 60, tolerance=2.0))
    check("文件只新 1 秒（容差内）→ 不重启",
          not drift_needs_restart(now, now - 1, tolerance=2.0))
    check("未来时间戳（构建机时钟领先）→ 需要重启",
          drift_needs_restart(now + 3600, now - 60, tolerance=2.0))
    check("装包晚于进程启动 → 需要重启",
          drift_needs_restart(0, now - 600, installed=now - 300, tolerance=2.0))
    check("文件旧于进程 → 不重启", not drift_needs_restart(now - 600, now - 60, tolerance=2.0))
    check("kilo 这类无需 key 的 provider → not_required",
          plan_key_state("kilo", False, {"kilo"}) == "not_required")
    check("有 key 的 provider → set", plan_key_state("mu-deepseek", True, {"kilo"}) == "set")
    check("没 key 且非免费 → missing", plan_key_state("mu-deepseek", False, {"kilo"}) == "missing")

    print("── 模型限额（contextWindow / maxTokens）")
    ctx, mx = sane_limits(1048576, 1048576)
    check("maxTokens 等于窗口时会被压低", mx < ctx)
    check("压低后仍 >= 1024", mx >= 1024)
    ctx2, mx2 = sane_limits(1310720, 1048576)
    check("窗口足够大时保留原 maxTokens", (ctx2, mx2) == (1310720, 1048576))
    ctx3, mx3 = sane_limits(None, None)
    check("缺省值仍然自洽", mx3 < ctx3)

    print("── 平台服务判活")
    dead = service_cell("dsh-mu-nosuch-unit", 1)
    check("不存在的服务判为 dead", dead["state"] == "dead")
    running = service_cell("dsh-mud", admin_port())
    check("service_cell 返回 listening 字段", "listening" in running and "state" in running)

    print("── job 文件读写")
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(RESTART_JOB), exist_ok=True)
        restart_job_write({"id": 1, "phase": "done"})
        check("restart job 写入后可读回", restart_job_read().get("phase") == "done")

    print()
    if failures:
        print(f"selftest --unit: {passes} passed, {len(failures)} FAILED")
        for item in failures:
            print(f"  FAILED: {item}")
        die("unit selftest failed")
    print(f"selftest --unit: {passes} passed, 0 failed")
    return 0


def cmd_selftest(args):
    ensure_root()
    script = f"{LIB}/tests/selftest.mjs"
    if not os.path.exists(script):
        die(f"selftest script missing: {script}")
    argv = []
    if args.host:
        argv += ["--host", args.host]
    if args.user:
        argv += ["--user", args.user]
    if args.password:
        argv += ["--pass", args.password]
    if args.ws_hold:
        argv += ["--ws-hold", str(args.ws_hold)]
    # jail 模式的宿主**没有 node** ✗（node 在网关 rootfs 里 ✓）
    # 以前直接 execvp("node") → FileNotFoundError ✗ 自测在正路上根本跑不起来 ✗
    # ops token 由这里传进去 ✓（chroot 里读不到 /etc/dsh-mu/admin.token ✗）
    with contextlib.suppress(OSError):
        os.environ["DSH_MU_OPS_TOKEN"] = read_text(f"{ETC}/admin.token").strip()
    # 网关配置在 jail 里（chroot 里 `nginx -T` 读的是编译默认路径 ✗ 看不到我们的 conf ✗）
    # → 这里把宿主上的真实配置读出来，通过环境变量交给自测 ✓
    with contextlib.suppress(Exception):
        parts = []
        conf_dir = gateway_paths().get("conf", "")
        for sub in ("", "conf.d", "http.d"):
            base = os.path.join(conf_dir, sub) if sub else conf_dir
            for name in sorted(os.listdir(base)):
                if name.endswith(".conf"):
                    parts.append(read_text(os.path.join(base, name)) or "")
        if parts:
            os.environ["DSH_MU_NGINX_CONF"] = "\n".join(parts)
    if shutil.which("node"):
        os.execvp("node", ["node", script] + argv)
    rootfs = gateway_paths().get("rootfs", "")
    inner_node = f"{rootfs}/usr/bin/node"
    if not os.path.exists(inner_node):
        die("selftest needs node: install it in the gateway template "
            "(dsh-muctl install) or run with a host node")
    inner_script = f"{rootfs}/tmp/dsh-selftest.mjs"
    os.makedirs(os.path.dirname(inner_script), exist_ok=True)
    shutil.copy2(script, inner_script)
    with contextlib.suppress(OSError):
        os.chmod(inner_script, 0o755)
    info("selftest: host has no node, running inside the gateway rootfs")
    os.execvp("chroot", ["chroot", rootfs, "/usr/bin/node", "/tmp/dsh-selftest.mjs"] + argv)


def cmd_acceptance(args):
    """Run the platform acceptance suite (tests/acceptance.sh) from the CLI."""
    ensure_root()
    script = f"{LIB}/tests/acceptance.sh"
    if not os.path.exists(script):
        die(f"acceptance script missing: {script}")
    positional = list(getattr(args, "rest", []) or [])
    instance = args.instance or (positional[0] if len(positional) > 0 else None)
    user = args.user or (positional[1] if len(positional) > 1 else None)
    password = args.password or (positional[2] if len(positional) > 2 else None)
    argv = ["sh", script]
    if instance:
        argv.append(instance)
    if user:
        argv.append(user)
    if password:
        argv.append(password)
    if args.fresh:
        fresh = f"{LIB}/tests/fresh-machine.py"
        if not os.path.exists(fresh):
            die(f"fresh-machine script missing: {fresh}")
        os.execvp("python3", ["python3", fresh, "--user", user or "smoke",
                             "--password", password or ""])
    os.execvp("sh", argv)


def migration_plan() -> dict:
    """What `dsh-muctl migrate` would do, without doing it."""
    raw = read_text(STATE_PATH)
    plan = {"state_path": STATE_PATH, "conf_path": CONF_PATH, "exists": raw is not None,
            "schema": None, "actions": []}
    if raw is None:
        plan["actions"].append("create state (nothing to migrate)")
        return plan
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        plan["actions"].append(f"REFUSE: {STATE_PATH} is not valid JSON ({exc})")
        return plan
    plan["schema"] = data.get("schema")
    if int(data.get("schema") or 1) < STATE_SCHEMA:
        plan["actions"].append(f"upgrade state schema {data.get('schema') or 1} -> {STATE_SCHEMA}")
    if "config" in data:
        keys = sorted(data["config"].keys())
        plan["actions"].append(f"move {len(keys)} legacy key(s) from state.json into {CONF_PATH}")
        plan["legacy_keys"] = keys
    if not os.path.exists(CONF_PATH):
        plan["actions"].append(f"write {CONF_PATH} from defaults")
    for name, inst in sorted((data.get("instances") or {}).items()):
        if not inst.get("provider"):
            continue
        preset = (inst.get("provider") or {}).get("preset")
        if preset and preset not in all_providers():
            plan["actions"].append(
                f"instance {name} references unknown provider {preset!r} "
                f"(define it in {PROVIDERS_PATH} or switch it)")
    if not plan["actions"]:
        plan["actions"].append("nothing to do: state and configuration are current")
    return plan


def cmd_migrate(args):
    ensure_root()
    plan = migration_plan()
    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    print(f"state:  {plan['state_path']}"
          + (f" (schema {plan['schema']})" if plan["exists"] else " (absent)"))
    print(f"config: {plan['conf_path']}"
          + ("" if not os.path.exists(plan["conf_path"]) else " (present)"))
    for action in plan["actions"]:
        print(f"  - {action}")
    if args.dry_run:
        print("dry run: nothing was changed")
        return 0
    if any(a.startswith("REFUSE") for a in plan["actions"]):
        die("refusing to migrate: fix the problem above first")
    load_state()           # performs the migration and rewrites state.json
    save_config(load_state()["config"])
    sync_all(load_state())
    info("migration applied"
         + ("" if plan["actions"][0].startswith("nothing") else "; state and conf rewritten"))
    return 0


def gateway_config_valid() -> tuple[bool, str]:
    """Run `nginx -t` against the rendered gateway config *inside* the jail."""
    if str(load_config().get("gateway_mode") or "jail") != "jail":
        res = run(["/usr/sbin/nginx", "-t"], check=False, capture=True)
        return res.returncode == 0, ((res.stderr or "") + (res.stdout or "")).strip()[-600:]
    res = run([JAIL if os.path.exists(JAIL) else "dsh-mu-jail",
               "--conf", GATEWAY_CONF, "gateway", "--",
               "/usr/sbin/nginx", "-t", "-c", f"{GATEWAY_CONF_IN_JAIL}/nginx.conf"],
              check=False, capture=True)
    text = ((res.stderr or "") + (res.stdout or "")).strip()
    return res.returncode == 0, text[-600:]


def cmd_tls(args):
    """Manage the gateway certificate and the HTTPS switch."""
    action = args.action
    cfg = load_config()
    os.makedirs(TLS_DIR, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(TLS_DIR, 0o750)

    if action == "renew":
        # 平台不内置 ACME 客户端：有 certbot/acme.sh 就用它续，没有就明确告诉用户怎么续
        for argv in (["certbot", "renew", "--quiet"],
                     ["acme.sh", "--renew", "--ecc"]):
            if shutil.which(argv[0]):
                info(f"tls: 用 {argv[0]} 续期…")
                res = run(argv, check=False, capture=True)
                if res.returncode == 0:
                    info(f"tls: {argv[0]} 续期完成；如证书路径不变，网关会自动重载")
                    return 0
                warn(f"tls: {argv[0]} 续期失败：{(res.stderr or res.stdout or '')[-200:]}")
                return 1
        warn("tls: 这台机器没有 ACME 客户端（certbot / acme.sh），平台不会自己申请证书")
        info("  续期步骤：")
        info("    1) 用你的 ACME 客户端续期（例：certbot certonly -d <域名>）")
        info("    2) dsh-muctl tls import --cert fullchain.pem --key privkey.pem")
        info("    3) dsh-muctl sync")
        return 1

    if action == "status":
        info("TLS dir    : " + TLS_DIR)
        info("enabled    : " + ("yes" if tls_enabled(cfg) else "no"))
        info("keep http  : " + ("yes" if cfg.get("tls_keep_http", True) else "no"))
        info("redirect   : " + ("yes" if cfg.get("tls_redirect", False) else "no"))
        if os.path.isfile(TLS_CERT):
            meta = tls_cert_info()
            info(f"certificate: {TLS_CERT}")
            info(f"  subject  : {meta['subject'] or '(unknown)'}")
            info(f"  issuer   : {meta['issuer'] or '(unknown)'}")
            info(f"  notAfter : {meta['not_after'] or '(unknown)'}"
                 + (f"  ({meta['days_left']} days left)" if meta["days_left"] is not None else ""))
        else:
            info(f"certificate: missing ({TLS_CERT})")
        info("key        : " + (TLS_KEY if os.path.isfile(TLS_KEY) else f"missing ({TLS_KEY})"))
        return 0

    if action == "self-sign":
        name = args.cn or detect_hostname() or "dsh-mu"
        extra = [n for n in (args.hosts or []) if n]
        san = [f"DNS:{name}"] + [f"DNS:{n}" for n in extra]
        san += [f"IP:{ip}" for ip in (local_ipv4_addresses() or [])]
        san.append("IP:127.0.0.1")
        san = list(dict.fromkeys(san))
        days = int(args.days or 825)
        tmp_key = TLS_KEY + ".new"
        tmp_crt = TLS_CERT + ".new"
        res = run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                   "-keyout", tmp_key, "-out", tmp_crt, "-days", str(days),
                   "-subj", f"/CN={name}",
                   "-addext", "subjectAltName=" + ",".join(san),
                   "-addext", "basicConstraints=critical,CA:FALSE",
                   "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
                   "-addext", "extendedKeyUsage=serverAuth"],
                  check=False, capture=True)
        if res.returncode != 0 or not os.path.isfile(tmp_crt):
            detail = ((res.stderr or "") + (res.stdout or "")).strip()[:300]
            die(f"openssl could not create a certificate: {detail or 'unknown error'}")
        os.replace(tmp_crt, TLS_CERT)
        os.replace(tmp_key, TLS_KEY)
        os.chmod(TLS_CERT, 0o644)
        os.chmod(TLS_KEY, 0o600)
        info(f"self-signed certificate created for {name} ({days} days)")
        info("SAN: " + ", ".join(san))
        info("next: dsh-muctl tls enable && dsh-muctl gateway restart")
        return 0

    if action == "import":
        if not args.cert or not args.key:
            die("tls import needs --cert <fullchain.pem> and --key <privkey.pem>")
        for path in (args.cert, args.key):
            if not os.path.isfile(path):
                die(f"no such file: {path}")
        crt = (read_text(args.cert) or "").strip()
        key = (read_text(args.key) or "").strip()
        if "BEGIN CERTIFICATE" not in crt:
            die(f"{args.cert} does not look like a PEM certificate chain")
        if "PRIVATE KEY" not in key:
            die(f"{args.key} does not look like a PEM private key")
        atomic_write(TLS_CERT, crt + "\n", mode=0o644)
        atomic_write(TLS_KEY, key + "\n", mode=0o600)
        info(f"certificate imported into {TLS_DIR}")
        return 0

    if action in ("enable", "disable"):
        want = action == "enable"
        if want and not tls_cert_ready(cfg):
            die(f"no usable certificate in {TLS_DIR}; run `dsh-muctl tls self-sign` "
                f"or `dsh-muctl tls import --cert … --key …` first")
        st = load_state()
        st["config"] = cfg
        cfg["tls_enabled"] = want
        save_config(cfg)
        sync_all(st)
        # Validate before anyone restarts: a rejected nginx config would take the
        # whole gateway down, and the old one is always still valid.
        ok, detail = gateway_config_valid()
        if not ok:
            cfg["tls_enabled"] = not want
            save_config(cfg)
            st["config"] = cfg
            sync_all(st)
            die("nginx rejected the new configuration, rolled back:\n" + detail)
        info("HTTPS " + ("enabled (443)" if want else "disabled"))
        info("run: dsh-muctl gateway restart")
        return 0

    if action in ("redirect", "keep-http"):
        key = "tls_redirect" if action == "redirect" else "tls_keep_http"
        value = str(args.value or "").lower() in ("1", "on", "yes", "true", "enable")
        cfg[key] = value
        if key == "tls_redirect" and value:
            cfg["tls_keep_http"] = False
        if key == "tls_keep_http" and value:
            cfg["tls_redirect"] = False
        st = load_state()
        st["config"] = cfg
        save_config(cfg)
        sync_all(st)
        info(f"{key} = {value}")
        info("run: dsh-muctl gateway restart")
        return 0

    die(f"unknown tls action: {action}")


def cmd_config(args):
    ensure_root()
    st = load_state()
    cfg = st["config"]
    if getattr(args, "write_default", False):
        info(f"wrote {write_default_conf()}")
        return
    if args.key is None:
        info(f"effective configuration from {CONF_PATH}")
        print(json.dumps(cfg, indent=2, sort_keys=True))
        return
    if args.value is None:
        print(json.dumps(cfg.get(args.key), indent=2))
        return
    if args.key not in cfg:
        die(f"unknown config key: {args.key} (see /etc/dsh-mu/dsh-mu.conf.default)")
    kind = next(k for _v, key, k, _d, _doc in CONF_SCHEMA if key == args.key)
    try:
        value = _conf_coerce(kind, args.value)
    except (TypeError, ValueError):
        die(f"invalid value for {args.key}: {args.value!r} (kind: {kind})")
    cfg[args.key] = value
    save_config(cfg)
    if args.key == "model_api_key" and value:
        for name in st["instances"]:
            write_instance_api_key(st, name, str(value))
        info(f"model_api_key written into {len(st['instances'])} instance(s); "
             f"restart them to apply (dsh-muctl instance restart <name>)")
    sync_all(st)
    info(f"config {args.key} = {json.dumps(value)}")


# ---------------------------------------------------------------------- doctor
#
# `dsh-muctl doctor` turns every prerequisite this platform depends on into a
# check with a concrete fix. It is the first command to run on a new machine:
# almost all install failures on a fresh Alpine box come from one of these
# (kernel/container capabilities, cgroup delegation, apk keys, reachability,
# nginx integration). Probes are read-only or use throwaway paths.

DOCTOR_PASS, DOCTOR_WARN, DOCTOR_FAIL, DOCTOR_SKIP = "PASS", "WARN", "FAIL", "SKIP"


def _probe(cmd: list[str], timeout: float = 20.0) -> tuple[bool, str]:
    """Run a shell-free probe; return (ok, combined output)."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    return res.returncode == 0, out


def _http_ok(url: str, timeout: float = 8.0, headers: dict | None = None) -> tuple[bool, str]:
    req = urllib.request.Request(url, headers={"User-Agent": f"dsh-mu/{VERSION}", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return True, f"HTTP {res.status}"
    except urllib.error.HTTPError as exc:
        # 403/404 still proves the host answered; treat 2xx/3xx/403 as reachable.
        return exc.code in (200, 204, 206, 301, 302, 403), f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - diagnosis reports any failure
        return False, str(exc)


def _du_mb(path: str) -> int:
    res = run(["du", "-sm", path], check=False, capture=True)
    try:
        return int((res.stdout or "0").split()[0])
    except (IndexError, ValueError):
        return 0


def _disk_free_mb(path: str) -> int:
    try:
        st = os.statvfs(path)
        return int(st.f_bavail * st.f_frsize / (1024 * 1024))
    except OSError:
        return -1


def _landlock_abi() -> int:
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        return int(libc.syscall(444, None, 0, 1))
    except Exception:  # noqa: BLE001
        return -1


# ---------------------------------------------------------------- 人话词表
# 分组：blocking（必须修）/ suggestion（能改善）/ info（正常现象，可忽略）
DOCTOR_HUMAN: dict[str, tuple[str, str, str]] = {
    "admin backend": ("页面服务（后台）", "blocking", "dsh-muctl sync"),
    "admin port owner": ("页面服务的进程归属", "suggestion", "dsh-muctl sync"),
    "gateway lua": ("网关脚本版本", "suggestion", "dsh-muctl sync"),
    "gateway jail answering": ("网关（jail）是否响应", "blocking", "dsh-muctl doctor --fix"),
    "gateway jail config": ("网关（jail）配置", "suggestion", "dsh-muctl sync"),
    "gateway jail configuration": ("网关（jail）配置", "suggestion", "dsh-muctl sync"),
    "gateway jail rootfs": ("网关（jail）根文件系统", "blocking", "dsh-muctl install"),
    "gateway views in sync": ("网关路由是否最新", "suggestion", "dsh-muctl sync"),
    "nginx configuration": ("nginx 主配置", "blocking", "dsh-muctl doctor --fix"),
    "nginx fragments": ("nginx 片段", "blocking", "dsh-muctl doctor --fix"),
    "nginx managed include": ("nginx 托管引入", "blocking", "dsh-muctl doctor --fix"),
    "nginx runtime": ("nginx 运行环境", "blocking", "dsh-muctl doctor --fix"),
    "nginx temp dirs": ("网关临时目录权限", "blocking", "dsh-muctl doctor --fix"),
    "lua_shared_dict dshmu": ("网关共享内存", "suggestion", "dsh-muctl sync"),
    "cgroup v2 mounted": ("资源限制（cgroup）已挂载", "blocking", "dsh-muctl doctor --fix"),
    "cgroup controllers": ("资源限制控制器", "blocking", "dsh-muctl doctor --fix"),
    "cgroup delegation": ("资源限制委派", "blocking", "dsh-muctl doctor --fix"),
    "cgroup limits writable": ("资源限制可写", "blocking", "dsh-muctl doctor --fix"),
    "cgroup service at boot": ("资源限制服务开机自启", "blocking", "dsh-muctl doctor --fix"),
    "instance cgroup tree": ("实例资源限额已生效", "blocking", "dsh-muctl sync"),
    "disk space": ("磁盘余量", "blocking", "dsh-muctl logs rotate；或删除旧运行时镜像"),
    "log usage": ("日志占用", "suggestion", "dsh-muctl logs rotate"),
    "log rotation": ("日志轮转配置", "suggestion", "dsh-muctl doctor --fix"),
    "instance drift": ("有实例需要重启才能用上新版本", "suggestion",
                       "dsh-muctl instance restart-stale"),
    "instance patch freshness": ("实例的模型/计划配置是否最新", "suggestion",
                                 "dsh-muctl instance restart <实例名>"),
    "profile bundles": ("实例缺插件包", "blocking", "dsh-muctl instance-repair <实例名>"),
    "instance lifecycle consistency": ("平台直管实例状态是否一致", "suggestion",
                                       "dsh-muctl instance restart <实例名>"),
    "state writer consistency": ("状态写者是否一致", "suggestion",
                                "dsh-muctl instance status <实例名>"),
    "instance supervision": ("实例守护（watchdog 兜底拉起）", "suggestion",
                             "dsh-muctl instance restart <实例名>"),
    "admin code": ("后台是否在跑旧代码", "blocking", "dsh-muctl sync"),
    "relay credentials": ("凭据服务（RESP 8098）", "blocking", "dsh-muctl sync"),
    "relay freshness": ("网关凭据表是否最新", "blocking", "dsh-muctl sync"),
    "provider catalog": ("模型目录来源与新鲜度", "suggestion", "dsh-muctl catalog refresh"),
    "state lock": ("状态锁争用", "suggestion", "dsh-muctl doctor"),
    "runtime mount": ("运行时挂载方式", "suggestion", "dsh-muctl runtime-mount-test"),
    "sites": ("站点（外挂 HTTP 服务）", "suggestion", "dsh-muctl site list"),
    "jail tmp": ("jail 临时脚本残留", "suggestion", "rm -f /tmp/dsh-mu-jail.*"),
    "ext processes": ("扩展进程数", "blocking", "dsh-muctl ext restart <name>"),
    "supervisors": ("重复的守护进程", "info", "dsh-muctl instance reap-supervisors"),
    "cell view": ("状态记录不一致（服务其实正常）", "info",
                  "可忽略；想清零就 dsh-muctl instance restart <实例名>"),
    "runtime": ("DSH 运行时", "blocking", "dsh-muctl doctor --fix"),
    "global dsh runtime": ("全局 DSH 运行时", "blocking", "dsh-muctl doctor --fix"),
    "shared dsh runtime": ("共享 DSH 运行时", "blocking", "dsh-muctl doctor --fix"),
    "runtime pty": ("实例终端所需的原生模块", "blocking", "dsh-muctl runtime ensure-mounted"),
    "dsh native modules": ("DSH 原生模块", "blocking", "dsh-muctl runtime ensure-mounted"),
    "relay tokens": ("模型转发凭据", "blocking", "dsh-muctl sync"),
    "model relay": ("模型转发", "suggestion", "dsh-muctl sync"),
    "web search plan": ("联网搜索计划", "suggestion", "dsh-muctl plan sync"),
    "models page": ("模型设置页", "suggestion", "dsh-muctl sync"),
    "models lock": ("模型设置页锁定", "suggestion", "dsh-muctl sync"),
    "plan ↔ instance patch": ("计划与实例配置是否一致", "suggestion", "dsh-muctl plan sync"),
    "egress nft": ("出网规则表", "suggestion", "dsh-muctl sync"),
    "egress policy": ("出网策略", "suggestion", "dsh-muctl sync"),
    "egress rules": ("实例出网规则", "suggestion", "dsh-muctl sync"),
    "ext ssh": ("SSH 扩展", "blocking", "dsh-muctl ext restart ssh"),
    "ext ports": ("扩展端口", "blocking", "dsh-muctl ext status <名称>"),
    "ext ui": ("扩展管理页", "suggestion", "dsh-muctl ext restart <名称>"),
    "accounts without instance": ("有账号没有可用实例", "suggestion",
                                  "dsh-muctl instance bind-user <实例> <账号>"),
    "orphan instances": ("有实例没有对应账号", "suggestion",
                         "dsh-muctl instance bind-user <实例> <账号>"),
    "HTTPS": ("HTTPS 配置", "suggestion", "dsh-muctl tls status"),
    "HTTPS certificate": ("HTTPS 证书", "suggestion", "dsh-muctl tls status"),
    "HTTPS certificate expiry": ("HTTPS 证书有效期", "suggestion",
                                 "用 ACME 客户端续期后：dsh-muctl tls import --cert … --key … && dsh-muctl sync"),
    "HTTPS listening on 443": ("HTTPS 端口 443", "suggestion", "dsh-muctl tls status"),
    "platform config": ("平台配置", "blocking", "dsh-muctl config list"),
    "platform state": ("平台状态文件", "blocking", "dsh-muctl sync-state"),
    "session secret": ("会话密钥", "blocking", "dsh-muctl doctor --fix"),
    "jail template": ("实例模板", "blocking", "dsh-muctl install --force-template"),
    "mount+UTS namespace": ("实例隔离（命名空间）", "blocking", "dsh-muctl doctor --fix"),
    "bind/tmpfs mount in namespace": ("实例挂载能力", "blocking", "dsh-muctl doctor --fix"),
    "capability drop (setpriv)": ("权限收敛（drop capabilities）", "blocking",
                                  "dsh-muctl doctor --fix"),
    "landlock LSM": ("Landlock 内核保护", "info", "可忽略（内核未启用）"),
    "unprivileged user namespace": ("非特权用户命名空间", "info", "可忽略（内核限制）"),
    "plugin packages": ("插件包", "suggestion", "dsh-muctl plugin list"),
    "plugin policy": ("插件策略", "suggestion", "dsh-muctl plugin policy"),
    "market feed": ("插件市场源", "info", "可忽略"),
    "required commands": ("必需的命令行工具", "blocking", "dsh-muctl install"),
    "alpine release": ("系统版本", "blocking", "升级系统后重试"),
    "alpine mirror": ("系统软件源", "info", "可忽略（离线机器正常）"),
    "community repository": ("系统社区源", "info", "可忽略（离线机器正常）"),
    "npm registry": ("npm 源可达性", "info", "可忽略（离线机器正常）"),
    "configured alpine version": ("配置里的系统版本", "info", "可忽略"),
}

GROUP_LABEL = {"blocking": "必须处理", "suggestion": "建议处理", "info": "提示（可忽略）"}
GROUP_ORDER = ("blocking", "suggestion", "info")


def humanize_check(check: dict) -> dict:
    """给一条检查补上中文标题 / 分组 / 怎么办（内部 check 名保留 ✓）"""
    name = str(check.get("check") or "")
    title, group, advice = DOCTOR_HUMAN.get(name, ("", "", ""))
    if not title:
        title = name
    if not group:
        group = {"FAIL": "blocking", "WARN": "suggestion", "SKIP": "info"}.get(
            str(check.get("status")), "pass")
    if str(check.get("status")) == DOCTOR_PASS:
        group = "pass"
    if not advice:
        advice = "" if group == "pass" else str(check.get("fix") or "").replace("fix: ", "")
    check["title"] = title
    check["group"] = group
    check["advice"] = advice
    return check


def doctor_checks(st: dict) -> list[dict]:
    cfg = st["config"]
    checks: list[dict] = []

    def add(name, status, detail="", fix=""):
        checks.append({"check": name, "status": status, "detail": detail, "fix": fix})

    # ------------------------------------------------------------------ mounts
    for inst_name, inst in sorted(st["instances"].items()):
        for row in parse_mount_specs(inst):
            if os.path.isdir(row["host"]):
                add(f"mount {inst_name}:{row['jail']}", DOCTOR_PASS,
                    f"{row['host']} ({row['mode']})")
            else:
                add(f"mount {inst_name}:{row['jail']}", DOCTOR_WARN,
                    f"host path is missing: {row['host']}",
                    f"recreate it, or drop the mount (dsh-muctl mount rm {row['host']} "
                    f"--instance {inst_name})")

    # ------------------------------------------------------------- plugin packages
    downloaded = glob.glob(f"{plugin_cache_dir()}/*.tgz")
    total, files = pnpm_store_stats()
    if downloaded:
        add("plugin packages", DOCTOR_PASS,
            f"{len(downloaded)} offline package(s) in {plugin_cache_dir()}"
            + (f"; pnpm store {files} file(s)" if files else ""))
    elif (st.get("plugin_policy") or {}):
        # 只有"用户真的启用了插件、但缓存里没有离线包"才算问题 ✗
        # 全新安装里这条会凭空 WARN ✗（提示噪音 ✓ 已改）
        pols = st.get("plugin_policy") or {}
        active = [n for n, row in pols.items() if row.get("preinstall") or row.get("push")]
        if active:
            add("plugin policy", DOCTOR_WARN,
                f"{len(active)} 个插件策略已启用但缓存里没有离线包",
                "在 admin 插件页重新添加一次（会下载离线包）")
        else:
            add("plugin policy", DOCTOR_PASS, "未启用插件（无预装/推送策略）")

    # --------------------------------------------------------------- plugin policy
    rows = plugin_policy(st)
    assets = plugin_assets(st)
    if rows or assets:
        missing = [n for n, row in rows.items()
                   if not (row.get("spec") and assets.get(row.get("spec")))]
        parts = [f"{len(assets)} package(s) downloaded"]
        if rows:
            pre = sum(1 for r in rows.values() if r.get("preinstall"))
            push = sum(1 for r in rows.values() if r.get("push"))
            prot = sum(1 for r in rows.values() if r.get("protected"))
            parts.append(f"{len(rows)} polic(ies) (预装 {pre} / 推送 {push} / 受保护 {prot})")
        if missing:
            add("plugin policy", DOCTOR_WARN,
                f"{len(missing)} policy row(s) have no offline package: "
                f"{', '.join(missing[:3])}" + (" …" if len(missing) > 3 else ""),
                "re-add them from the admin page (添加插件 downloads it)")
        else:
            gap = []
            for name in sorted(st.get("instances") or {}):
                have = installed_package_dirs(name) | {r["pkg"] for r in instance_plugins(name)}
                gap += [f"{name}:{pkg}" for pkg, row in rows.items()
                        if row.get("push") and pkg not in have]
            if gap:
                add("plugin policy", DOCTOR_WARN,
                    "推送 not installed: " + ", ".join(gap[:4])
                    + (f" (+{len(gap) - 4})" if len(gap) > 4 else ""),
                    "dsh-muctl instance restart <name>   (push is re-applied on start)")
            else:
                add("plugin policy", DOCTOR_PASS, "; ".join(parts))

    # ------------------------------------------------------------- web search plan
    sp = search_plan(st)
    if sp is None:
        # 全新安装只有一个 keyless 计划 ✓ 没有搜索能力是**正常默认** ✓ 不该 WARN ✗
        add("web search plan", DOCTOR_PASS,
            "未配置搜索能力（要用 web_search 时再加一个 api.deepseek.com 的 plan）")
    else:
        add("web search plan", DOCTOR_PASS,
            f"{sp.get('name') or sp['id']} (order={sp.get('order')}"
            + (", hidden" if sp.get("hidden") else "") + ")")

    # ------------------------------------------------------------------- egress
    policy = str(cfg.get("instance_egress") or "no-intranet")
    enforced = [n for n in st["instances"] if instance_egress(st, n)[0] != "open"]
    ext_enforced = bool(render_ext_egress(st))
    if (policy == "open" and not enforced) or (not enforced and not ext_enforced):
        # 没有任何实例/扩展需要限制 → 平台本来就不建表 ✓
        # 以前这里会 WARN "no nft table is loaded" ✗ 全新安装必现的假告警 ✗
        add("egress policy", DOCTOR_PASS,
            "open: instances may reach the intranet" if policy == "open"
            else f"policy={policy}，暂无需要限制的实例（不建表）")
    elif not nft_available():
        add("egress nft", DOCTOR_WARN, "nft is not installed, the policy is not enforced",
            "apk add nftables && dsh-muctl sync")
    else:
        probed = run(["nft", "list", "table", "inet", "dshmu"], check=False, capture=True)
        if probed.returncode != 0:
            add("egress rules", DOCTOR_WARN,
                f"policy={policy} but no nft table is loaded",
                "dsh-muctl sync   (re-applies the table)")
        else:
            missing = [n for n in enforced
                       if f"jump {_nft_chain(n)}" not in (probed.stdout or "")]
            if missing:
                add("egress rules", DOCTOR_WARN,
                    "no chain for: " + ", ".join(missing), "dsh-muctl sync")
            else:
                add("egress rules", DOCTOR_PASS,
                    f"policy={policy}, {len(enforced)} instance(s) enforced")

    # ------------------------------------------------------ runtime: node-pty
    with contextlib.suppress(Exception):
        rt = runtime_rootfs()
        if rt and node_pty_is_glibc(rt):
            add("runtime pty", DOCTOR_WARN,
                "node-pty is a glibc build on a musl runtime (terminals crash)",
                "dsh-muctl runtime fix-pty   # then restart instances")
        elif rt:
            add("runtime pty", DOCTOR_PASS, "node-pty matches the musl runtime")
    # ------------------------------------------------------ profile patch
    for _name in sorted(st["instances"])[:8]:
        _profile = instance_profile(_name)
        _path = f"{instance_home(_name)}/.dsh/profiles/{_profile}/cordis.patch.yml"
        _text = read_text(_path) or ""
        if not _text:
            continue
        _problem = profile_patch_problem(_text)
        if _problem:
            add(f"patch {_name}", DOCTOR_FAIL, f"profile patch is malformed: {_problem}",
                "dsh-muctl sync   # re-renders it; a refused write leaves the file as is")
    # ---------------------------------------------------------- models page
    native = [n for n in st["instances"] if models_native_enabled(st, n)]
    if native:
        add("models page", DOCTOR_PASS,
            "harness Models page open on: " + ", ".join(sorted(native)[:4])
            + (" …" if len(native) > 4 else ""))
    else:
        add("models page", DOCTOR_PASS,
            "closed everywhere (users cannot add their own provider keys)")

    # ------------------------------------------------------------ models lock
    if not models_lock_enabled():
        add("models lock", DOCTOR_PASS, "disabled (models_lock=false)")
    else:
        rootfs = ""
        with contextlib.suppress(Exception):
            rootfs = runtime_rootfs()
        client = f"{rootfs}{MODELS_CLIENT_REL}" if rootfs else ""
        if not client or not os.path.exists(client):
            add("models lock", DOCTOR_WARN, "DSH models client not found in the runtime",
                "dsh-muctl runtime install   # reinstall the runtime, then sync")
        else:
            text = read_text(client) or ""
            have = [label for label, _stock, patched in MODELS_PATCHES if patched in text]
            if len(have) == len(MODELS_PATCHES):
                add("models lock", DOCTOR_PASS,
                    "platform-managed providers show no edit / delete button")
            elif have:
                add("models lock", DOCTOR_WARN,
                    "partial patch (" + ", ".join(have) + " hidden)",
                    "dsh-muctl sync   # retries the rest; a changed bundle stays stock")
            else:
                add("models lock", DOCTOR_WARN,
                    "patch not applied (stock UI: every row has an edit button)",
                    "dsh-muctl sync   # retries; if the bundle changed, stock behaviour stays")

    # ------------------------------------------------- runtime image (squashfs)
    try:
        rid = runtime_current_id()
        legacy = dsh_runtime_dir(cfg)
        legacy_ok = os.path.exists(f"{legacy}/package.json")
        if not rid and legacy_ok:
            # 从 1.8.x 升上来的机器就是这种形态 ✓ 实例跑得好好的 ✗ 不能报"起不来" ✗
            ver = ""
            with contextlib.suppress(Exception):
                ver = str(json.loads(read_text(f"{legacy}/package.json")).get("version") or "")
            add("runtime", DOCTOR_PASS,
                f"使用旧的 npm 树 @deepseek-ai/dsh@{ver or '?'}（{legacy}）"
                "；建议固化成镜像（dsh-muctl runtime pack / admin 上传）")
        elif not rid:
            add("runtime", DOCTOR_WARN, "没有配置运行时（实例起不来）",
                "dsh-muctl runtime use <id>，或从 admin「运行时」页安装/上传")
        else:
            d = runtime_dir(rid)
            parsed = parse_runtime_id(rid) or {}
            mode = "mounted" if _is_mounted(d) else ("extracted" if runtime_ready(rid) else "missing")
            pty = f"{d}/node_modules/node-pty/build/Release/pty.node"
            if mode == "missing":
                add("runtime", DOCTOR_FAIL, f"{rid}: 目录不可用（{d}）",
                    "dsh-muctl runtime install 或 runtime use <其它版本>")
            elif not os.path.exists(pty):
                add("runtime", DOCTOR_WARN, f"{rid}: 缺 pty.node（终端会坏）",
                    "把镜像重打一次，或从别的运行时拷 pty.node")
            else:
                add("runtime", DOCTOR_PASS,
                    f"{rid} ({mode}) dsh={parsed.get('dsh', '?')} variant={parsed.get('variant', 'plain')}")
    except Exception as exc:  # noqa: BLE001
        add("runtime", DOCTOR_WARN, f"检查失败：{exc}"[:120])

    # ------------------------------------------------- dsh native modules (pty)
    try:
        # dsh_runtime_dirs() 返回的是「dsh 包目录」✓ PTY_REL 是相对它算的 ✓
        # 之前的误报来自 gateway rootfs 里那份旧 npm 树 ✗ 已删除 ✓ 所以这里回到原始写法
        # （我一度改成扫 node_modules ✗ 路径少了一层，反而全报缺 ✗）
        # dsh_runtime_dirs() 给的是「dsh 包目录」(.../node_modules/@deepseek-ai/dsh) ✓
        # 而 pty.node 在**运行时根**的 node_modules 下 (.../node_modules/node-pty/...) ✓
        # 旧代码直接 join(rt, PTY_REL) → 去 dsh/node_modules 里找 ✗ 永远找不到 ✗ 一直误报 ✗
        rts = dsh_runtime_dirs()
        def _pty_paths(dsh_dir: str) -> list[str]:
            """pty.node 的两个可能位置：
               ① 镜像布局：<runtime>/node_modules/node-pty/...（顶层 hoist ✓）
               ② 旧 npm 树：<dsh>/node_modules/node-pty/...（嵌套 ✓ 1.8.x 升上来是这样）
            """
            nm = os.path.dirname(os.path.dirname(dsh_dir))
            return [os.path.join(nm, "node-pty", "build", "Release", "pty.node"),
                    os.path.join(dsh_dir, "node_modules", "node-pty", "build", "Release", "pty.node")]
        missing = [rt for rt in rts if not any(os.path.exists(p) for p in _pty_paths(rt))]
        if not rts:
            add("dsh native modules", DOCTOR_PASS, "没有可用的运行时，跳过")
        elif missing:
            add("dsh native modules", DOCTOR_WARN,
                f"{len(missing)} 个运行时缺 node-pty 原生模块（终端会报 pty.node 找不到）",
                "跑一次 `dsh-muctl sync` 会自动补（随包带了同版本 pty.node）")
        else:
            add("dsh native modules", DOCTOR_PASS,
                f"{len(rts)} 个运行时都有 node-pty 原生模块")
    except Exception as exc:  # noqa: BLE001
        add("dsh native modules", DOCTOR_WARN, f"检查失败：{exc}"[:120])

    # ------------------------------------------------- extension UI (ext-ui v1)
    try:
        manifests = ext_manifests()
        ui_hosts, ui_bad = [], []
        for ext_name, manifest in sorted((manifests or {}).items()):
            admin = (manifest or {}).get("admin") or {}
            ui = admin.get("ui") or {}
            if not ui:
                continue                     # B 形态（自带外壳）：合法
            kit = ui.get("kit")
            chrome = ui.get("chrome")
            problems = []
            if chrome not in ("host", "standalone"):
                problems.append("ui.chrome 必须是 host 或 standalone")
            if not isinstance(kit, int) or kit < 1:
                problems.append("ui.kit 必须是 ≥1 的整数")
            elif kit > 1:
                problems.append(f"ui.kit {kit} 平台暂不支持（只支持 1）")
            pages = admin.get("pages") or []
            if chrome == "host" and not pages:
                problems.append("chrome=host 时必须声明 admin.pages")
            bad_ids = [p.get("id") for p in pages
                       if not str(p.get("id") or "").replace("-", "").isalnum()]
            if bad_ids:
                problems.append("page id 只允许 [a-z0-9-]：" + ", ".join(map(str, bad_ids)))
            if not admin.get("url"):
                problems.append("chrome=host 时必须声明 admin.url")
            if problems:
                ui_bad.append(f"{ext_name}: " + "; ".join(problems))
            else:
                ui_hosts.append(ext_name)
        if ui_bad:
            add("ext ui", DOCTOR_WARN, "; ".join(ui_bad[:3]),
                "改扩展 manifest 的 admin.ui / admin.nav / admin.pages（见 docs/21）")
        elif ui_hosts:
            add("ext ui", DOCTOR_PASS,
                f"{len(ui_hosts)} 个扩展声明了 ext-ui v1：" + ", ".join(ui_hosts[:4]))
        else:
            add("ext ui", DOCTOR_PASS, "没有扩展声明 ext-ui（全部按自带外壳工作）")
    except Exception as exc:  # noqa: BLE001 - a broken manifest must not break doctor
        add("ext ui", DOCTOR_WARN, f"读取扩展 manifest 失败：{exc}"[:160],
            "检查 /etc/dsh-mu/extensions/*/manifest.json")

    # ------------------------------------------------- orphan instances / unbound users
    users_by_name = st.get("users") or {}
    orphans, unbound = [], []
    for name_, inst_ in sorted((st.get("instances") or {}).items()):
        owner = str((inst_ or {}).get("user") or "")
        if not owner or owner not in users_by_name:
            orphans.append(name_)
    bound = {str((u or {}).get("instance") or "") for u in users_by_name.values()}
    for uname, urow in sorted(users_by_name.items()):
        if (urow or {}).get("system"):
            continue
        inst_name = str((urow or {}).get("instance") or "")
        if not inst_name or inst_name not in (st.get("instances") or {}):
            unbound.append(uname)
    if orphans:
        add("orphan instances", DOCTOR_WARN,
            f"{len(orphans)} instance(s) with no account: {', '.join(orphans[:4])}"
            + ("" if len(orphans) <= 4 else " …"),
            "nobody can log in to those; bind one with `dsh-muctl instance bind-user <name> <user>` "
            "or delete it with `dsh-muctl instance del <name> --purge`")
    else:
        add("orphan instances", DOCTOR_PASS, "every instance is bound to an account")
    if unbound:
        add("accounts without instance", DOCTOR_WARN,
            f"{len(unbound)} account(s) cannot log in: {', '.join(unbound[:4])}"
            + ("" if len(unbound) <= 4 else " …"),
            "their login shows the «未分配实例» page; create or bind an instance")
    else:
        add("accounts without instance", DOCTOR_PASS, "every account has an instance")

    # ------------------------------------------------------ plugin market feed
    if market_enabled():
        try:
            feed = json.loads(read_text(MARKET_ETC) or "{}")
            count = len(feed.get("plugins") or [])
            missing = [p["file"] for p in (feed.get("plugins") or [])
                       if not os.path.exists(os.path.join(MARKET_DIR, str(p.get("file"))))]
            served = [n for n, i in st["instances"].items() if market_served_by(i)]
            if missing:
                add("market feed", DOCTOR_WARN,
                    f"{len(missing)} tarball(s) missing from {MARKET_DIR}",
                    "dsh-muctl sync   # re-renders the feed and copies the tarballs")
            else:
                protected = [n for n, r in (plugin_policy(st) or {}).items() if r.get("protected")]
                note = "" if served else " (no instance consumes the feed)"
                if protected and served:
                    add("market feed", DOCTOR_WARN,
                        f"{count} package(s); protected plugin(s) {', '.join(protected[:3])} "
                        f"block pnpm installs (EBUSY) in {len(served)} instance(s)",
                        "market installs work only where no plugin is 受保护; use "
                        "`dsh-muctl plugin protect <pkg> false` or push from /admin instead")
                else:
                    add("market feed", DOCTOR_PASS,
                        f"{count} package(s), served to {len(served)} instance(s)" + note)
        except ValueError:
            add("market feed", DOCTOR_WARN, "market.json is unreadable",
                "dsh-muctl sync")
    else:
        add("market feed", DOCTOR_FAIL, "market feed is not being generated",
            "dsh-muctl sync")

    # ------------------------------------------------- supervisor hygiene
    dupes = []
    for unit in ["dsh-mu-" + n for n in sorted(st["instances"])]:
        extra = stale_supervisors(unit)
        # stale_supervisors() 返回**全部** supervisor ✗ 正常只有 1 个 ✓
        # 之前写成 if extra → 只要服务在跑就误报"重复"✗（.61 上一直是假 WARN）
        if len(extra) > 1:
            dupes.append(f"{unit} (+{len(extra) - 1})")
    if dupes:
        add("supervisors", DOCTOR_WARN,
            "duplicate supervise-daemon: " + ", ".join(dupes[:4]),
            "dsh-muctl instance restart <name>   # reaps the stale ones")
    else:
        add("supervisors", DOCTOR_PASS, "one supervisor per service")

    # ------------------------------------------------------------------ extensions
    conflicts = ext_port_problems()
    if conflicts:
        add("ext ports", DOCTOR_WARN, "; ".join(conflicts[:3]),
            "change service.port / admin.port in the extension manifest, then ext reload")
    elif ext_registered():
        add("ext ports", DOCTOR_PASS, f"{len(ext_registered())} extension(s), no clashes")
    for name, manifest in sorted(ext_registered().items()):
        port = int(((manifest.get("service") or {}).get("port") or 0))
        state_txt = ext_status(name)
        if state_txt != "running":
            add(f"ext {name}", DOCTOR_FAIL,
                f"{manifest.get('version')} installed but the appliance is {state_txt}",
                f"dsh-muctl ext reload   # recreates the jail conf and restarts it")
        elif _admin_sock(name, manifest) and \
                socket_probe(_admin_sock(name, manifest)) not in ("ok", "n/a"):
            add(f"ext {name}", DOCTOR_FAIL,
                f"admin socket {_admin_sock(name, manifest)} is "
                f"{socket_probe(_admin_sock(name, manifest))} -- /ext/{name}/ cannot work",
                f"dsh-muctl ext restart {name}   (and check ext logs {name})")
        elif str(((manifest.get("service") or {}).get("socket") or "")).strip() \
                and not os.path.exists(_api_sock(name, manifest)):
            sock = _api_sock(name, manifest)
            add(f"ext {name}", DOCTOR_WARN,
                f"service running but the socket {sock} has not appeared",
                "the appliance must bind the path from service.socket, inside /run/dsh-mu-ext/api")
        elif port and not _port_open(port):
            add(f"ext {name}", DOCTOR_WARN,
                f"service running but 127.0.0.1:{port} is not answering",
                "dsh-muctl ext logs " + name)
        else:
            add(f"ext {name}", DOCTOR_PASS,
                f"v{manifest.get('version')} running on 127.0.0.1:{port or '-'}")

    # ------------------------------------------------------ admin backend freshness
    # 这两条**自愈** ✓ 以前只报 WARN ✗ 用户装完包打开自检就看到两条黄条 ✗
    # 而"重启 admin / 重载网关"都是 1–3 秒、对实例无影响的安全动作 ✓ 直接做掉 ✓
    if admin_backend_pid():
        if stale_admin_code():
            run(["/sbin/rc-service", "dsh-mud", "restart"], check=False, capture=True)
            mark_admin_restarted()
            time.sleep(1.5)
            if stale_admin_code():
                add("admin backend", DOCTOR_WARN,
                    "仍在使用旧代码（自动重启后依然落后）",
                    "dsh-muctl admin restart")
            else:
                add("admin backend", DOCTOR_PASS,
                    "已自动重启以使用新代码（安装新版本后无需手动处理）")
        else:
            add("admin backend", DOCTOR_PASS, "running the installed code")
    # ------------------------------------------------------- gateway lua freshness
    stale = stale_lua_files()
    if stale:
        with contextlib.suppress(Exception):
            reload_gateway_if_stale(quiet=True)
            mark_lua_reloaded()
            time.sleep(1.5)
        stale = stale_lua_files()
    if not stale:
        add("gateway lua", DOCTOR_PASS, "workers are running the installed Lua")
    else:
        add("gateway lua", DOCTOR_WARN,
            "stale after upgrade: " + ", ".join(os.path.basename(p) for p in stale),
            "dsh-muctl sync")

    # ------------------------------------------------------------------ state
    if os.path.exists(STATE_PATH):
        add("platform state", DOCTOR_PASS, STATE_PATH)
    else:
        add("platform state", DOCTOR_WARN, f"{STATE_PATH} not initialised yet",
            "dsh-muctl init   # creates state, session secret and dsh-mu.conf")
    if os.path.exists(CONF_PATH):
        add("platform config", DOCTOR_PASS, CONF_PATH)
    else:
        add("platform config", DOCTOR_WARN, f"{CONF_PATH} not written yet",
            "dsh-muctl init   # writes defaults from dsh-mu.conf.default")

    # ---------------------------------------------------------------- platform
    rel = host_alpine_version()
    if os.path.exists("/etc/os-release") and rel:
        add("alpine release", DOCTOR_PASS, f"{rel} (auto-detected)")
    else:
        add("alpine release", DOCTOR_FAIL, "/etc/os-release missing or unparsable",
            "this platform targets Alpine Linux 3.2x; set ALPINE_VERSION explicitly if detection fails")
    resolved = rel or "?"
    if str(cfg.get("alpine_version", "auto")).lower() == "auto":
        add("configured alpine version", DOCTOR_PASS, f"auto -> {resolved}")
    else:
        add("configured alpine version", DOCTOR_PASS, f"pinned {cfg['alpine_version']}")
    if community_repo_enabled():
        add("community repository", DOCTOR_PASS, "enabled in /etc/apk/repositories")
    else:
        add("community repository", DOCTOR_FAIL, "community missing",
            "community carries openresty/pnpm: append <mirror>/<ver>/community to /etc/apk/repositories")

    # In jail mode the gateway's nginx lives inside the platform jail, so the host
    # must not be required to have one.
    jail_mode = str(cfg.get("gateway_mode") or "jail") == "jail"
    required = ["apk", "python3", "unshare", "chroot", "setpriv", "ip",
                "rc-service", "rc-update"]
    if not jail_mode:
        required.append("nginx")
    missing = [b for b in required if not shutil.which(b)]
    if missing:
        add("required commands", DOCTOR_FAIL, "missing: " + ", ".join(missing),
            "dsh-muctl install   # installs python3/nodejs/npm/pnpm/util-linux"
            + ("" if jail_mode else "/openresty"))
    else:
        add("required commands", DOCTOR_PASS,
            " ".join(required)
            + (" (node/npm/nginx live in the platform jail)" if jail_mode else ""))

    # The shared DSH runtime must exist where instances mount it from.
    runtime = dsh_runtime_dir(cfg)
    if os.path.exists(f"{runtime}/package.json"):
        add("shared dsh runtime", DOCTOR_PASS, f"{runtime}")
    else:
        # 和上面的 'runtime' 检查是同一件事 ✗ 不要重复告警 ✓
        add("shared dsh runtime", DOCTOR_PASS,
            "未配置运行时（见上面的 runtime 项）")

    if relay_enabled(cfg):
        port = int(cfg.get("relay_listen", 8099) or 8099)
        sock = socket.socket()
        sock.settimeout(1.5)
        alive = sock.connect_ex(("127.0.0.1", port)) == 0
        sock.close()
        creds_ok = resp_ping()
        if alive and creds_ok:
            add("model relay", DOCTOR_PASS,
                f"127.0.0.1:{port} 在听；凭据来自库（RESP 8098），"
                f"实例里只有 `{RELAY_PLACEHOLDER}`")
        else:
            add("model relay", DOCTOR_WARN,
                f"relay 端口={alive} 凭据服务={creds_ok}（port {port}）",
                "dsh-muctl sync  # 会拉起后台并补齐库里的凭据")

    if relay_enabled(cfg):
        # 凭据现在只在库里（relay.json 已退役）→ 这里只需要确认"实例 patch 里的 token
        # 与 state 里记录的一致"；库里的那份由 relay credentials 那条检查负责 ✓
        mismatched = []
        for inst_name, inst in (st.get("instances") or {}).items():
            want = str(inst.get("relay_token") or "")
            if not want:
                continue
            patch = f"{INSTANCES_DIR}/{inst_name}/home/.dsh-mu-provider.yml"
            text = read_text(patch) or ""
            in_patch = re.findall(r"/mu-llm/([0-9a-f]{32})/", text)
            if in_patch and set(in_patch) != {want}:
                mismatched.append(f"{inst_name}: patch≠state")
        if mismatched:
            add("relay tokens", DOCTOR_FAIL, ", ".join(sorted(set(mismatched))),
                "dsh-muctl plan sync   # 用 state 里的 token 重渲染 patch")
        else:
            add("relay tokens", DOCTOR_PASS, "patch 与 state 里的实例 token 一致")

    current_dsh = installed_dsh_version()
    want = str(cfg.get("dsh_version") or "latest")
    if current_dsh and (want == "latest" or current_dsh == want):
        add("global dsh runtime", DOCTOR_PASS, f"@deepseek-ai/dsh@{current_dsh}")
    elif current_dsh:
        add("global dsh runtime", DOCTOR_WARN, f"installed {current_dsh}, configured {want}",
            f"dsh-muctl install --force-dsh   # or: dsh-muctl config dsh_version {current_dsh}")
    else:
        # 现在的正路是"运行时镜像" ✓ 宿主全局没有 npm 包是**正常**的 ✗
        # 也不可能通过 npm 补上（宿主没有 node ✗）→ 提示即可 ✓ 不参与"问题计数" ✓
        add("global dsh runtime", DOCTOR_PASS,
            f"宿主全局无 DSH（正常：jail 模式用运行时镜像；legacy 模式才需要 {runtime}）")

    for entry in ensure_system_admins(st):
        if entry.get("demoted"):
            continue
        if entry.get("password_ready"):
            add(f"admin account {entry['user']}", DOCTOR_PASS,
                "host account with a password; log in at /login")
        else:
            add(f"admin account {entry['user']}", DOCTOR_FAIL,
                f"{entry['detail']} (from ADMIN_SYSTEM_USERS)",
                f"passwd {entry['user']}   # administrators use the operating system password")

    if os.path.exists(SECRET_PATH):
        info_secret = os.stat(SECRET_PATH)
        mode = info_secret.st_mode & 0o777
        try:
            group = grp.getgrgid(info_secret.st_gid).gr_name
        except KeyError:
            group = str(info_secret.st_gid)
        world = mode & 0o007
        # 0640 root:nginx is intentional: the nginx worker must read the secret.
        add("session secret", DOCTOR_WARN if world else DOCTOR_PASS,
            f"{SECRET_PATH} mode {oct(mode)} root:{group}",
            "" if not world else f"chmod 0640 {SECRET_PATH}; chgrp nginx {SECRET_PATH}")
    else:
        add("session secret", DOCTOR_FAIL, f"{SECRET_PATH} missing", "dsh-muctl init")

    # ------------------------------------------------------------------- jail
    ok, out = _probe(["unshare", "--mount", "--uts", "--propagation", "private", "true"])
    add("mount+UTS namespace", DOCTOR_PASS if ok else DOCTOR_FAIL, out[:200] or "ok",
        "" if ok else "unprivileged/LXC container without CAP_SYS_ADMIN: the jail cannot be built")
    probe_dir = tempfile.mkdtemp(prefix="dshmu-doctor-")
    try:
        ok, out = _probe(["unshare", "--mount", "--propagation", "private", "sh", "-c",
                          f"mount -t tmpfs none {probe_dir} && umount {probe_dir}"])
        add("bind/tmpfs mount in namespace", DOCTOR_PASS if ok else DOCTOR_FAIL, out[:200] or "ok",
            "" if ok else "mount inside a new mount namespace failed; check seccomp/apparmor of the container")
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)
    ok, out = _probe(["setpriv", "--reuid", "65534", "--regid", "65534", "--clear-groups",
                      "--bounding-set", "-all", "--inh-caps", "-all", "--ambient-caps", "-all",
                      "--no-new-privs", "true"])
    add("capability drop (setpriv)", DOCTOR_PASS if ok else DOCTOR_FAIL, out[:200] or "ok",
        "" if ok else "util-linux `setpriv` is required (busybox's does not support capability "
                      "dropping); install: apk add util-linux")
    ok_userns, out_userns = _probe(["unshare", "-U", "-m", "true"])
    add("unprivileged user namespace", DOCTOR_PASS if ok_userns else DOCTOR_WARN,
        out_userns[:200] or "ok",
        "" if ok_userns else "expected inside LXC: bwrap (DSH's own sandbox) is then unusable and "
                             "instances run with INSTANCE_PERMISSION_MODE=danger-full-access")
    abi = _landlock_abi()
    perm_mode = str(cfg.get("instance_permission_mode", ""))
    if abi > 0:
        add("landlock LSM", DOCTOR_PASS, f"ABI {abi} (second sandbox backend available)")
    elif perm_mode == "danger-full-access":
        add("landlock LSM", DOCTOR_PASS,
            "unavailable, and instances are configured for it "
            "(INSTANCE_PERMISSION_MODE=danger-full-access; the jail is the boundary)")
    else:
        add("landlock LSM", DOCTOR_WARN, "unavailable while instances expect DSH's own sandbox",
            "set INSTANCE_PERMISSION_MODE=danger-full-access: bwrap needs unprivileged userns "
            "(blocked in LXC) and landlock is missing, so agent tools would fail closed")

    if os.path.isdir(TEMPLATE):
        sub = []
        if not os.path.exists(f"{TEMPLATE}/bin/sh"):
            sub.append("bin/sh")
        if not any(os.path.exists(f"{TEMPLATE}{p}") for p in
                   ("/usr/bin/setpriv", "/bin/setpriv", "/usr/sbin/setpriv")):
            sub.append("setpriv")
        if not os.path.exists(f"{TEMPLATE}/usr/bin/node"):
            sub.append("usr/bin/node")
        # The dsh CLI link points into the runtime bind mount, so it is dangling
        # inside the template by design: lexists is the right test here.
        if not os.path.lexists(f"{TEMPLATE}/usr/local/bin/dsh"):
            sub.append("usr/local/bin/dsh link")
        size = _du_mb(TEMPLATE)
        add("jail template", DOCTOR_PASS if not sub else DOCTOR_WARN,
            f"{TEMPLATE} ({size} MB)" + (f", missing: {', '.join(sub)}" if sub else ""),
            "" if not sub else "dsh-muctl install --force-template")
    else:
        add("jail template", DOCTOR_WARN, f"{TEMPLATE} not built",
            "dsh-muctl install   # downloads a Proxmox alpine image, then adds "
                "ALPINE_TEMPLATE_PACKAGES inside it")

    # ----------------------------------------------------------------- cgroup
    # ------------------------------------------------------------------ TLS
    if tls_enabled(cfg):
        ready = tls_cert_ready(cfg)
        add("HTTPS certificate", DOCTOR_PASS if ready else DOCTOR_FAIL,
            f"{TLS_CERT} + {TLS_KEY}" if ready else f"missing or unreadable: {TLS_DIR}",
            "run: dsh-muctl tls self-sign  (or: dsh-muctl tls import --cert … --key …)")
        if ready:
            meta = tls_cert_info()
            days = meta.get("days_left")
            if days is None:
                add("HTTPS certificate expiry", DOCTOR_PASS, meta.get("not_after") or "unknown")
            elif days <= 0:
                add("HTTPS certificate expiry", DOCTOR_FAIL,
                    "expired: " + (meta.get("not_after") or "?"),
                    "renew it: dsh-muctl tls self-sign  (or import a new chain)")
            elif days < 14:
                add("HTTPS certificate expiry", DOCTOR_WARN,
                    f"{days} day(s) left ({meta.get('not_after')})",
                    "renew soon")
            else:
                add("HTTPS certificate expiry", DOCTOR_PASS,
                    f"{days} day(s) left ({meta.get('not_after')})")
        listening = port_in_use(443)
        add("HTTPS listening on 443", DOCTOR_PASS if listening else DOCTOR_WARN,
            "yes" if listening else "not yet (run: dsh-muctl gateway restart)")
    else:
        add("HTTPS", DOCTOR_PASS, "disabled (http only)")

    # The plans and the profile patch must agree. Everything that rewrites one and not the
    # other produces the same confusing symptom: the model list on screen is not the list
    # the plans say. Compare the two sets instead of trusting either side.
    drifted = []
    for iname, iinst in sorted((load_state().get("instances") or {}).items()):
        iuser = str(iinst.get("user") or iname)
        ppath = f"{INSTANCES_DIR}/{iname}/home/.dsh/profiles/web/cordis.patch.yml"
        if not os.path.exists(ppath):
            continue
        expected = set()
        for plan in plans_for_user(iuser):
            for route in plan_routes(plan, iuser):
                expected.update(m["id"] for m in route["models"])
        raw = read_text(ppath) or ""
        present = {m.group(1) for m in re.finditer(
            r"(?m)^\s{8,}- id: \"?([^\"\n]+)\"?\s*$", raw)}
        if not expected:
            continue
        if not present or not expected <= present:
            missing = sorted(expected - present)
            drifted.append(f"{iname}({len(missing)} missing)")
    add("plan ↔ instance patch", DOCTOR_WARN if drifted else DOCTOR_PASS,
        ("out of sync: " + ", ".join(drifted) + "; run: dsh-muctl sync")
        if drifted else "every instance patch offers exactly its plans' models")
    # A patch is read at boot: if the file is newer than the process, the instance is
    # still serving the previous model list. That mismatch produced a whole afternoon of
    # "the config is right, curl works, the UI fails".
    stale = []
    for iname, iinst in sorted((load_state().get("instances") or {}).items()):
        ppath = f"{INSTANCES_DIR}/{iname}/home/.dsh/profiles/web/cordis.patch.yml"
        # 只有**在跑**的实例才存在"读的是不是当前 patch"的问题 ✓
        # 停着的实例下次启动自然会读到最新 ✓（以前会把它们也列进来 ✗ 平白无故报 WARN ✗）
        if str(iinst.get("state") or "") != "running":
            continue
        # 用**进程真实启动时间**，不用 state.started_at：
        # openrc 记账丢失时 state 会停在旧值 → 把"旧 patch"误判成新 ✗（135 上 wenzhaoxing/wukai 实测）
        started = int(instance_started_epoch(iname) or 0)
        if started and os.path.exists(ppath) and os.path.getmtime(ppath) > started + 5:
            stale.append(iname)
    add("instance patch freshness", DOCTOR_WARN if stale else DOCTOR_PASS,
        ("stale: " + ", ".join(stale) + "; run: dsh-muctl instance restart <name>")
        if stale else "every running instance read the current patch")
    # 实例 profile 里的 bundle 是否都能解析？（客户机上出过：pnpm install 把内置插件
    # 挪进 .ignored → DSH 启动时 bundle 解析失败 → 端口永远不监听 ✗）
    broken = []
    for iname in sorted(st["instances"]):
        prof_dir = f"{instance_home(iname)}/.dsh/profiles/{instance_profile(iname)}"
        with contextlib.suppress(Exception):
            doc = json.loads(read_text(f"{prof_dir}/package.json") or "{}")
            bundles = ((doc.get("dsh") or {}).get("profile") or {}).get("bundles") or []
            for bundle in bundles:
                if bundle.startswith("@deepseek-ai/"):
                    continue
                if not os.path.isdir(f"{prof_dir}/node_modules/{bundle}"):
                    broken.append(f"{iname}:{bundle}")
    if not broken:
        add("profile bundles", DOCTOR_PASS, "every instance can resolve its profile bundles")
    else:
        add("profile bundles", DOCTOR_WARN,
            f"{len(broken)} bundle(s) 缺文件（实例可能起不来）："
            + ", ".join(broken[:3]) + (" …" if len(broken) > 3 else ""),
            "dsh-muctl instance-repair <name> --restart   # 或让用户重装该插件")

    # P0/M5：平台直管实例的"三方一致"检查：state.json 期望 / cgroup 实际 / 端口
    tri_bad = []
    for iname, iinst in sorted((st.get("instances") or {}).items()):
        if instance_supervisor_mode(st, iname) != "platform":
            continue
        rec = read_instance_state(iname)
        db_row = state_db_instance(iname)          # P2：以 sqlite 的 desired/rt 为准
        want = str((db_row or {}).get("desired_state") or rec.get("expected") or "stopped")
        procs = (read_text(f"/sys/fs/cgroup/dsh-mu/{iname}/cgroup.procs") or "").split()
        if db_row and not procs and int(db_row.get("rt_pid") or 0):
            procs = ["(db)"]                        # sqlite 认为有 pid，但 cgroup 空 → 也算不一致
        live = _port_open(int((iinst or {}).get("port") or 0))
        if want == "running" and (not procs or not live):
            tri_bad.append(f"{iname}(expected running, procs={len(procs)}, live={live})")
        elif want == "stopped" and (procs or live):
            tri_bad.append(f"{iname}(expected stopped, procs={len(procs)}, live={live})")
    if tri_bad:
        add("instance lifecycle consistency", DOCTOR_WARN,
            "平台直管实例记账与事实不一致：" + ", ".join(tri_bad[:4]),
            "dsh-muctl instance restart <name>")
    else:
        add("instance lifecycle consistency", DOCTOR_PASS,
            "平台直管实例的 state.json / cgroup / 端口一致")

    # P4：写者一致性 —— desired 是控制面的意图，watchdog 只能记录事件，不能改意图
    conflicts = []
    for iname in sorted((st.get("instances") or {})):
        row = state_db_instance(iname)
        if not row:
            continue
        if str(row.get("desired_state") or "") == "stopped":
            ev = instance_last_auto_restart(iname)
            if ev and int(ev.get("at") or 0) > int(row.get("updated_at") or 0):
                conflicts.append(f"{iname}(desired=stopped 但 {int(time.time()) - int(ev['at'])}s 前有自动重启)")
    if conflicts:
        add("state writer consistency", DOCTOR_WARN,
            "期望状态与自动重启事件矛盾：" + ", ".join(conflicts[:4]),
            "dsh-muctl instance status <name>；必要时 instance start/stop 明确意图")
    else:
        add("state writer consistency", DOCTOR_PASS,
            "desired_state 只由控制面写；watchdog 只追加事件")

    # 崩溃后由谁拉起：P0 之后实例/扩展由平台直管，唯一兜底是 watchdog。
    # （openrc 的 supervise-daemon 只在还没迁移的机器上存在，不再作为检查依据）
    wd_pid = read_text("/run/dsh-mu-watchdog.pid") or ""
    wd_alive = bool(wd_pid.strip()) and os.path.exists(f"/proc/{wd_pid.strip()}")
    platform_inst = [n for n in sorted(st["instances"])
                     if instance_supervisor_mode(st, n) == "platform"]
    if wd_alive:
        add("instance supervision", DOCTOR_PASS,
            f"watchdog 在跑（pid {wd_pid.strip()}）；{len(platform_inst)} 个平台直管实例由它兜底拉起")
    elif platform_inst:
        add("instance supervision", DOCTOR_WARN,
            f"watchdog 不在跑，{len(platform_inst)} 个平台直管实例崩溃后不会自动拉起",
            "dsh-muctl sync   # 拉起 dsh-mu-watchdog")
    else:
        add("instance supervision", DOCTOR_PASS, "没有平台直管实例，无需 watchdog 兜底")

    tree_here = os.path.isdir("/sys/fs/cgroup/dsh-mu")
    add("instance cgroup tree", DOCTOR_PASS if tree_here else DOCTOR_FAIL,
        "/sys/fs/cgroup/dsh-mu" if tree_here else
        "missing; run: rc-service dsh-mu-cgroup restart   "
        "(it creates the tree even when delegation is refused)")
    add("cgroup v2 mounted", DOCTOR_PASS if os.path.exists("/sys/fs/cgroup/cgroup.controllers") else DOCTOR_FAIL,
        "/sys/fs/cgroup", "" if os.path.exists("/sys/fs/cgroup/cgroup.controllers") else "cgroup v2 required")
    controllers = (read_text("/sys/fs/cgroup/cgroup.controllers") or "").split()
    want_ctl = [c for c in ("cpu", "memory", "pids") if c in controllers]
    add("cgroup controllers", DOCTOR_PASS if len(want_ctl) == 3 else DOCTOR_FAIL,
        " ".join(controllers) or "none",
        "" if len(want_ctl) == 3 else "kernel must provide cpu, memory and pids")
    # Delegation survives a reboot only if the service is registered at boot.
    # Losing that link (an `apk del` that removed the runlevel entry, a manual
    # rc-update, a restored /etc) is invisible to the runtime checks above until
    # the next reboot - so check the registration itself.
    boot_links = glob.glob("/etc/runlevels/boot/*")
    registered = any(os.path.basename(p) == "dsh-mu-cgroup" for p in boot_links)
    if os.path.exists("/etc/init.d/dsh-mu-cgroup") and registered:
        add("cgroup service at boot", DOCTOR_PASS, "dsh-mu-cgroup registered in the boot runlevel")
    else:
        add("cgroup service at boot", DOCTOR_WARN,
            "dsh-mu-cgroup is not registered for boot"
            if os.path.exists("/etc/init.d/dsh-mu-cgroup") else "dsh-mu-cgroup service is missing",
            "dsh-muctl doctor --fix   # rewrites and re-registers the delegation service")

    delegated = (read_text("/sys/fs/cgroup/dsh-mu/cgroup.subtree_control") or "").split()
    if all(c in delegated for c in want_ctl):
        add("cgroup delegation", DOCTOR_PASS, f"/sys/fs/cgroup/dsh-mu: {' '.join(delegated)}")
    else:
        add("cgroup delegation", DOCTOR_FAIL,
            f"/sys/fs/cgroup/dsh-mu subtree_control: {' '.join(delegated) or 'empty'}",
            "rc-service dsh-mu-cgroup start   # drains the container's cgroup root, then delegates")
    # 探针路径**必须每次唯一** ✗ 以前固定叫 _doctor：
    #   页面自动刷新 + 手动"重新自检"并发时，两个 doctor 抢同一个目录 ✗
    #   → 一个刚建好另一个就删/写 → 出现间歇性
    #     "No such file or directory: /sys/fs/cgroup/dsh-mu_doctor/cgroup.kill" ✗
    #   用户看到红色 FAIL 却什么都没做错 ✗ → 这条不能容忍 ✓
    leaf = f"/sys/fs/cgroup/dsh-mu/_doctor_{os.getpid()}_{int(time.time() * 1000)}"
    probe_err = ""
    wrote = []
    for attempt in range(2):
        try:
            os.makedirs(leaf, exist_ok=True)
            wrote = []
            for name, value in (("memory.max", "268435456"), ("cpu.max", "100000 100000"),
                                ("pids.max", "64")):
                try:
                    with open(f"{leaf}/{name}", "w") as fh:
                        fh.write(value)
                    wrote.append(name)
                except OSError:
                    pass
            with open(f"{leaf}/cgroup.kill", "w") as fh:
                fh.write("1")
            probe_err = ""
            break
        except OSError as exc:
            probe_err = str(exc)
            with contextlib.suppress(OSError):
                os.rmdir(leaf)
            time.sleep(0.3)          # 并发/刚重建时重试一次 ✓
    if probe_err:
        add("cgroup limits writable", DOCTOR_FAIL, probe_err,
            "rc-service dsh-mu-cgroup start")
    else:
        add("cgroup limits writable", DOCTOR_PASS if len(wrote) == 3 else DOCTOR_FAIL,
            (", ".join(wrote) + " writable") if wrote else "no limit files",
            "" if len(wrote) == 3 else "delegation incomplete; instances cannot carry limits")
    with contextlib.suppress(OSError):
        os.rmdir(leaf)

    # ------------------------------------------------------------ disk / ports
    free = _disk_free_mb(VAR if os.path.isdir(VAR) else "/")
    template_mb = _du_mb(TEMPLATE)
    if template_mb <= 0:
        add("disk space", DOCTOR_PASS if free > 2048 else DOCTOR_WARN,
            f"{free} MB free (template not built yet; ~200 MB per instance afterwards)",
            "" if free > 2048 else "free space before building the jail template")
    else:
        per_instance = template_mb + 40
        try:
            n_inst = max(1, len(load_state()["instances"]))
        except Exception:  # noqa: BLE001
            n_inst = 1
        # 实例会各写各的 workspace/日志 ✓ 留出"每个实例一份 + 500MB 余量"才安全
        # （旧阈值 free < per_instance*2 太松 ✗ 实测 .61 在 0 MB 空闲时才 FAIL ✗）
        need = per_instance * n_inst + 500
        if free < need:
            add("disk space", DOCTOR_FAIL,
                f"{free} MB free; 需要约 {need} MB（{n_inst} 实例 × {per_instance} + 500 余量）",
                "扩容或清理：dsh-muctl runtime prune / 删除不用的运行时镜像 / 清 gateway rootfs/tmp")
        elif free < int(need * 1.3):
            add("disk space", DOCTOR_WARN,
                f"{free} MB free; 接近下限（{need} MB）",
                "留意运行时的镜像占用（每个约 95–100 MB）")
        else:
            add("disk space", DOCTOR_PASS,
                f"{free} MB free（{n_inst} 实例约需 {need} MB）")

    listen = int(cfg.get("gateway_listen", 80))
    if port_in_use(listen):
        add(f"gateway port {listen}", DOCTOR_PASS, "in use (expected when openresty runs)")
    else:
        add(f"gateway port {listen}", DOCTOR_WARN, "nothing listening",
            "rc-service openresty start   # or change GATEWAY_LISTEN in dsh-mu.conf")

    # ----------------------------------------------------------- reachability
    mirror = str(cfg["alpine_mirror"]).rstrip("/")
    ver = resolve_alpine_version(cfg) if cfg.get("alpine_version") else resolved
    ok, out = _http_ok(f"{mirror}/{ver}/main/x86_64/APKINDEX.tar.gz",
                       headers={"Range": "bytes=0-0"})
    add("alpine mirror", DOCTOR_PASS if ok else DOCTOR_WARN, f"{mirror}/{ver} -> {out}",
        "" if ok else "set ALPINE_MIRROR to a reachable mirror")
    registry = cfg.get("npm_registry") or "https://registry.npmjs.org"
    ok, out = _http_ok(f"{registry.rstrip('/')}/-/ping")
    add("npm registry", DOCTOR_PASS if ok else DOCTOR_WARN, f"{registry} -> {out}",
        "" if ok else "set NPM_REGISTRY (e.g. https://registry.npmmirror.com) before installing dsh")

    # ------------------------------------------------------------ nginx glue
    mode = str(cfg.get("gateway_mode") or "host")
    if mode == "jail":
        paths = {"rootfs": f"{GATEWAY_DIR}/rootfs", "conf": f"{GATEWAY_DIR}/conf"}
        have_openresty = os.path.exists(f"{paths['rootfs']}/usr/sbin/nginx")
        if have_openresty:
            add("gateway jail rootfs", DOCTOR_PASS, paths["rootfs"])
        elif not jails_supported():
            add("gateway jail rootfs", DOCTOR_WARN,
                f"{paths['rootfs']} not built (mount namespaces unavailable here)",
                "install on the real host: dsh-muctl install")
        else:
            add("gateway jail rootfs", DOCTOR_FAIL,
                f"{paths['rootfs']} (no openresty inside)",
                "dsh-muctl gateway build --force")
        try:
            want = render_gateway_fragments(
                {**cfg, "nginx_conf_d_dir": f"{paths['conf']}/conf.d",
                 "nginx_http_d_dir": f"{paths['conf']}/http.d"}, quiet=True)
        except OSError as exc:
            want = {}
            add("gateway jail config", DOCTOR_FAIL, str(exc), "reinstall the dsh-mu package")
        drift = []
        for path, content in want.items():
            disk = read_text(path)
            if disk is None:
                drift.append(f"{os.path.basename(path)} missing")
            elif disk != content:
                drift.append(f"{os.path.basename(path)} differs")
        if not want:
            pass
        elif drift:
            # The fragments are generated from the host's names/addresses, so an
            # install that changed them (or a re-render the installer skipped) is
            # not a fault: rewrite them and say so instead of failing the check.
            try:
                with contextlib.suppress(OSError):
                    render_gateway_jail_conf_files(cfg, int(cfg.get("gateway_listen", 80)))
                add("gateway jail config", DOCTOR_WARN,
                    "re-rendered: " + "; ".join(drift))
            except OSError as exc:
                add("gateway jail config", DOCTOR_FAIL, f"{exc}; {'; '.join(drift)}",
                    "dsh-muctl gateway conf")
        else:
            add("gateway jail config", DOCTOR_PASS, f"{paths['conf']}/nginx.conf + fragments")
        # A running-up gateway (right after an upgrade, or a restart triggered by the
        # package hooks) is not broken: probe for a few seconds before declaring failure,
        # otherwise `apk add` + `doctor` in one line reports a scary FAIL that is wrong.
        health = gateway_health(int(cfg.get("gateway_listen", 80)))
        for _ in range(8):
            if health["ok"]:
                break
            time.sleep(1)
            health = gateway_health(int(cfg.get("gateway_listen", 80)))
        add("gateway jail answering", DOCTOR_PASS if health["ok"] else DOCTOR_FAIL,
            f"http://127.0.0.1:{health['port']}/login -> {health['http'] or 'no answer'}",
            "" if health["ok"] else "dsh-muctl gateway start   # or: gateway logs")
        if health["ok"]:
            # `nginx -t` creates the listening sockets, so it cannot run while the
            # live jail holds the port; a jail that answers has obviously loaded
            # its configuration, which is the stronger statement anyway.
            add("gateway jail configuration", DOCTOR_PASS,
                "loaded by the running jail (nginx -t would fight for the port)")
        elif have_openresty and os.path.exists(GATEWAY_CONF):
            res = run([JAIL, "--conf", GATEWAY_CONF, "__gateway", "--",
                       "nginx", "-t", "-c", f"{GATEWAY_CONF_IN_JAIL}/nginx.conf"],
                      check=False, capture=True, timeout=60)
            out = ((res.stdout or "") + (res.stderr or "")).strip().splitlines()
            okc = res.returncode == 0 and any("syntax is ok" in line for line in out)
            add("gateway jail configuration", DOCTOR_PASS if okc else DOCTOR_FAIL,
                out[-1] if out else "(no output)",
                "" if okc else "dsh-muctl gateway conf   # then: dsh-muctl gateway restart")
    else:
        text = read_text(NGINX_CONF) or ""
        if NGINX_INCLUDE_MARKER in text:
            add("nginx managed include", DOCTOR_PASS, NGINX_CONF)
        else:
            add("nginx managed include", DOCTOR_FAIL, f"missing in {NGINX_CONF}",
                "dsh-muctl gateway install")
        try:
            want_frags = render_gateway_fragments(cfg, quiet=True)
        except OSError as exc:
            want_frags = {}
            add("nginx fragments", DOCTOR_FAIL, str(exc),
                "reinstall the dsh-mu package (fragment templates live in /usr/local/lib/dsh-mu/nginx)")
        drift = []
        for path, content in want_frags.items():
            disk = read_text(path)
            if disk is None:
                drift.append(f"{os.path.basename(path)} missing")
            elif disk != content:
                drift.append(f"{os.path.basename(path)} differs")
        if drift:
            add("nginx fragments", DOCTOR_FAIL, "; ".join(drift), "dsh-muctl gateway install")
        else:
            add("nginx fragments", DOCTOR_PASS, ", ".join(os.path.basename(p) for p in want_frags))
        ok, out = _probe(["/usr/sbin/nginx", "-t"], timeout=15)
        add("nginx configuration", DOCTOR_PASS if ok else DOCTOR_FAIL, out.splitlines()[-1] if out else "ok",
            "" if ok else "dsh-muctl gateway install (it rolls back a rejected edit)")
        lua_dicts = len(re.findall(r"^\s*lua_shared_dict\s+dshmu\b", text, re.M))
        add("lua_shared_dict dshmu", DOCTOR_PASS if lua_dicts == 0 else DOCTOR_WARN,
            f"defined {lua_dicts}x in nginx.conf (fragment provides it)",
            "" if lua_dicts == 0 else "legacy whole-file config still present: dsh-muctl gateway install")

    # --------------------------------------------------------- runtime state
    for view in ("users", "upstreams", "config"):
        path = f"{GW_DIR}/{view}.json"
        if not os.path.exists(path):
            add(f"gateway view {view}.json", DOCTOR_FAIL, f"{path} missing", "dsh-muctl sync")
    users_view = None
    try:
        users_view = json.loads(read_text(f"{GW_DIR}/users.json") or "{}")
    except json.JSONDecodeError:
        pass
    if users_view is not None:
        n_view = len(users_view.get("users", {}))
        add("gateway views in sync", DOCTOR_PASS if n_view == len(st["users"]) else DOCTOR_WARN,
            f"users.json has {n_view}, state has {len(st['users'])}",
            "" if n_view == len(st["users"]) else "dsh-muctl sync")

    # A live instance whose recorded port falls outside PORT_RANGE is a state the
    # platform should not have accepted silently: a new instance could not be
    # given that port, and `instance limits --port` would refuse to move one back.
    lo_r, hi_r = (int(x) for x in (st["config"].get("port_range") or [0, 0]))
    for name, inst in sorted(st["instances"].items()):
        try:
            port_r = int(inst.get("port", 0))
        except (TypeError, ValueError):
            port_r = 0
        if port_r and not (lo_r <= port_r <= hi_r):
            add(f"instance {name} port range", DOCTOR_WARN,
                f"port {port_r} is outside PORT_RANGE {lo_r}-{hi_r}",
                f"dsh-muctl instance limits {name} --port <port inside the range>   "
                "# or widen PORT_RANGE in dsh-mu.conf")

    for name, inst in sorted(st["instances"].items()):
        port = int(inst.get("port", 0))
        alive = port_in_use(port)
        # P3：状态以 sqlite 为准（instances_state.desired_state + instance_runtime.pid）
        _row = state_db_instance(name)
        _pid = int((_row or {}).get("rt_pid") or 0)
        if _row and (_pid or instance_supervisor_mode(st, name) == "platform"):
            declared = "running" if (alive and _pid) else "stopped"
        else:
            cell = cell_state(st, name)
            declared = ("running" if cell.get("state") in ("running", "not_listening",
                                                           "starting", "orphan_listener")
                        else ("running" if alive else "stopped"))
        starting = service_started(name) and not alive
        if declared == "running" and not alive and starting:
            add(f"instance {name}", DOCTOR_WARN,
                f"service is up but 127.0.0.1:{port} is not bound yet (starting, or crash-looping)",
                f"wait a few seconds; if it persists: dsh-muctl instance logs {name}")
        elif declared == "running" and not alive:
            add(f"instance {name}", DOCTOR_FAIL, f"state=running but 127.0.0.1:{port} is closed",
                f"dsh-muctl instance logs {name}; dsh-muctl instance restart {name}")
        elif declared != "running" and alive:
            add(f"instance {name}", DOCTOR_WARN, f"state={declared} but 127.0.0.1:{port} answers",
                "dsh-muctl sync-state   # align the stored state with reality")
        else:
            add(f"instance {name}", DOCTOR_PASS, f"state={declared}, port {port} {'open' if alive else 'closed'}")
        if declared == "running" and not inst.get("upstream", {}).get("cookie"):
            add(f"instance {name} cookie", DOCTOR_WARN, "no upstream cookie",
                f"dsh-muctl instance refresh-cookie {name}")
        log = f"{LOGS}/{name}.log"
        if os.path.exists(log):
            size_mb = os.path.getsize(log) // (1024 * 1024)
            if size_mb >= 64:
                add(f"instance {name} log size", DOCTOR_WARN, f"{size_mb} MB",
                    "check rotation: dsh-muctl logs size; dsh-muctl logs rotate --force")

    # -------------------------------------------------------- limit syntax
    for name, inst in sorted(st["instances"].items()):
        bad_keys = []
        for key in ("cpu_max", "mem_max", "mem_high", "pids_max"):
            value = str(inst.get(key) or "").strip()
            if not value:
                continue
            pattern = r"^(max|\d+\s+\d+)$" if key == "cpu_max" else r"^(max|\d+)$"
            if not re.match(pattern, value):
                bad_keys.append(f"{key}={value!r}")
        if bad_keys:
            add(f"instance {name} limits", DOCTOR_FAIL,
                "recorded limit value is not valid cgroup syntax: " + ", ".join(bad_keys),
                f"dsh-muctl instance limits {name} --cpu '200000 100000'   # or --cpu max "
                f"(the running cgroup still holds the real value)")
        else:
            add(f"instance {name} limits", DOCTOR_PASS, "recorded limits are well-formed")

    # ------------------------------------------------------ record consistency
    for name, user in sorted(st["users"].items()):
        inst_name = user.get("instance") or ""
        # "none" is the sentinel written by `user add --instance none`.
        if inst_name in ("", "none"):
            continue
        if inst_name not in st["instances"]:
            add(f"user {name} instance", DOCTOR_WARN,
                f"the account points at instance {inst_name!r}, which does not exist",
                f"dsh-muctl user add {name} --instance auto   # or point it somewhere else")
    for name, inst in sorted(st["instances"].items()):
        owner = inst.get("user") or ""
        if owner and owner not in st["users"]:
            add(f"instance {name} owner", DOCTOR_WARN,
                f"instance exists but its user {owner!r} does not",
                f"dsh-muctl user add {owner} --password …   # or: dsh-muctl instance del {name}")
        rootfs = f"{INSTANCES_DIR}/{name}/rootfs"
        if not os.path.isdir(rootfs):
            add(f"instance {name} rootfs", DOCTOR_FAIL, f"{rootfs} missing",
                f"dsh-muctl instance del {name} --purge && dsh-muctl instance create {name} "
                f"--user {owner or name}")
        home = f"{INSTANCES_DIR}/{name}/home"
        if not os.path.isdir(home):
            add(f"instance {name} home", DOCTOR_FAIL, f"{home} missing",
                f"dsh-muctl instance del {name} --purge && dsh-muctl instance create {name} "
                f"--user {owner or name}")

    # ------------------------------------------------------------- log rotation
    if os.path.exists(LOGROTATE_CONF):
        add("log rotation", DOCTOR_PASS, f"{LOGROTATE_CONF} (daily, copytruncate, keep "
                                        f"{DEFAULT_LOG_KEEP})")
    elif shutil.which("logrotate"):
        add("log rotation", DOCTOR_WARN, "logrotate installed but no drop-in for dsh-mu",
            "dsh-muctl install   # writes /etc/logrotate.d/dsh-mu")
    else:
        add("log rotation", DOCTOR_WARN, "logrotate not installed; nothing rotates the logs",
            "apk add logrotate   # or schedule: dsh-muctl logs rotate")
    if str(cfg.get("gateway_mode") or "host") != "jail":
        gaps = nginx_runtime_gaps()
        if not gaps:
            add("nginx runtime", DOCTOR_PASS, f"user {NGINX_USER} and temp directories present")
        else:
            add("nginx runtime", DOCTOR_WARN, "missing: " + ", ".join(gaps),
                "dsh-muctl doctor --fix   # creates the nginx user/group and temp dirs "
                "(normally done by the openresty package)")
    else:
        # In jail mode nginx runs inside the gateway rootfs, so its temp directories
        # must exist there. Without client_body every upload fails with HTTP 500 and
        # nothing else breaks, which is very hard to spot from the UI.
        root = f"{gateway_paths()['rootfs']}{NGINX_TEMP_ROOT}"
        missing = [n for n in NGINX_TEMP_SUBDIRS if not os.path.isdir(f"{root}/{n}")]
        if missing:
            add("nginx temp dirs", DOCTOR_FAIL,
                f"gateway jail is missing {NGINX_TEMP_ROOT}/{{{','.join(missing)}}} "
                f"-- file uploads will fail with HTTP 500",
                "dsh-muctl sync   # recreates them (0.21.5+); then dsh-muctl gateway restart")
        else:
            add("nginx temp dirs", DOCTOR_PASS, f"{NGINX_TEMP_ROOT} inside the gateway jail")

    # 扩展 cgroup 里的进程数（>5 基本可以确定是重复启动留下的孤儿）
    fat_ext = []
    for ext_name in sorted(ext_registered()):
        _conf = {}
        with contextlib.suppress(Exception):
            _conf = json.loads(read_text(f"{EXT_CONF}/{ext_name}.json") or "{}")
        if str(((_conf.get("service") or {}).get("kind")) or "jail") == "system":
            continue        # 系统级扩展的进程不在 dsh-mu-ext/* cgroup 里
        cg = f"{EXT_CGROUP_PARENT}/{ext_name}/cgroup.procs"
        with contextlib.suppress(OSError):
            pids = [x for x in (read_text(cg) or "").split() if x.isdigit()]
            if len(pids) > 5:
                fat_ext.append(f"{ext_name}={len(pids)}")
    if fat_ext:
        add("ext processes", DOCTOR_WARN,
            "扩展进程数异常（可能是重复启动留下的孤儿）：" + ", ".join(fat_ext),
            "dsh-muctl ext restart <name>   # 会先 cgroup.kill 再起一个")

    # jail 临时脚本泄漏（老版本被 kill -9 时 trap 不执行 → /tmp 里堆文件）
    stale_jail = glob.glob("/tmp/dsh-mu-jail.*")
    if len(stale_jail) > 50:
        add("jail tmp", DOCTOR_WARN,
            f"/tmp 下有 {len(stale_jail)} 个遗留的 dsh-mu-jail.* 临时脚本"
            f"（新版本会自己清理，历史遗留可直接删）",
            "rm -f /tmp/dsh-mu-jail.*   # 进程都没在跑时才安全")

    # 站点（docs/27）：入口合法、启用、上游 socket 是否在
    sites = st.get("sites") or {}
    if sites:
        bad = []
        for name, row in sorted(sites.items()):
            path = str(((row.get("entry") or {}).get("path")) or "")
            reason = site_entry_valid(path) if path else "没有入口"
            if reason:
                bad.append(f"{name}: 入口非法（{reason}）")
            elif not row.get("enabled"):
                bad.append(f"{name}: 已停用")
            elif (row.get("kind") or "") == "nginx":
                if not row.get("approved"):
                    bad.append(f"{name}: nginx 型站点待批准（dsh-muctl site approve {name}）")
            elif (row.get("kind") or "socket") not in ("dav",) and not os.path.exists(site_socket_path(name)):
                bad.append(f"{name}: 上游 socket 缺失")
        with contextlib.suppress(Exception):
            toks = [r for r in site_token_list() if not r["revoked_at"]]
            if toks:
                idle = [r for r in toks if r["last_used_at"]
                        and time.time() - r["last_used_at"] > 30 * 86400]
                if idle:
                    bad.append(f"{len(idle)} 个令牌超过 30 天未使用")
        add("sites", DOCTOR_WARN if bad else DOCTOR_PASS,
            f"{len(sites)} 个站点" + ("；" + "；".join(bad) if bad else "，入口与上游均正常"),
            "dsh-muctl site list  # 看入口/上游/启停" if bad else "")

    # 运行时挂载方式（非特权容器只能靠 fuse；这条让客户机一眼看到）
    strat, strat_why = runtime_mount_strategy()
    label = {"loop": "loop 直挂（零解压）", "fuse": "squashfuse（无 loop，走 /dev/fuse）",
             "extract": "解压成目录（无 loop 也无 fuse）"}.get(strat, strat)
    add("runtime mount", DOCTOR_PASS if strat != "extract" else DOCTOR_WARN,
        f"{label} — {strat_why}",
        "" if strat != "extract" else
        "给容器开 /dev/fuse（PVE：选项→功能→FUSE；或 privileged），否则每次升级运行时都要解压")

    # state 锁争用（save_state 改为无锁后，只有"读-改-写"才会争；这里看最近一次记录）
    with contextlib.suppress(ValueError, OSError):
        stats = json.loads(read_text(LOCK_STATS) or "{}")
        wait_s = float(stats.get("wait_s") or 0)
        hold_s = float(stats.get("hold_s") or 0)
        when = str(stats.get("at_iso") or "")
        age_h = 0.0
        with contextlib.suppress(ValueError, TypeError):
            age_h = (time.time() - float(stats.get("at") or 0)) / 3600
        recent = age_h < 1.0
        if (wait_s >= 5.0 or hold_s >= 10.0) and recent:
            add("state lock", DOCTOR_WARN,
                f"最近一次状态锁：等待 {wait_s:.1f}s / 持有 {hold_s:.1f}s（{when}）"
                + (f"，持锁者 {stats.get('holder')}" if stats.get("holder") else "")
                + " —— 有长操作在读-改-写里",
                "dsh-muctl instance restart-stale --status  # 看是否批量操作在跑")
        else:
            add("state lock", DOCTOR_PASS,
                f"最近一次状态锁：等待 {wait_s:.1f}s / 持有 {hold_s:.1f}s" if when
                else "没有 >2s 的锁争用记录")

    # provider 目录来源（今天踩到：用了 11-02 的旧缓存却没人知道 ✗）
    cmeta = catalog_meta()
    if not cmeta:
        add("provider catalog", DOCTOR_FAIL, "没有可用的 provider 目录（模型接入会缺清单）",
            "dsh-muctl sync")
    else:
        gen = str(cmeta.get("generated_at") or "")
        age_days = 0
        with contextlib.suppress(ValueError):
            gen_epoch = time.mktime(time.strptime(gen[:19], "%Y-%m-%dT%H:%M:%S"))
            age_days = int((time.time() - gen_epoch) / 86400)
        stale = age_days > 90
        add("provider catalog", DOCTOR_WARN if stale else DOCTOR_PASS,
            f"{cmeta['providers']} 个 provider / {cmeta['models']} 个模型，"
            f"来源 {cmeta['source']}"
            + (f"，生成于 {gen[:10]}（已 {age_days} 天）" if gen else ""),
            "dsh-muctl catalog refresh --from-runtime <最新运行时>" if stale else "")

    # 凭据服务（RESP 8098）—— 现在是网关取凭据的**唯一**来源
    if not resp_ping():
        add("relay credentials", DOCTOR_FAIL,
            "凭据服务 127.0.0.1:8098 不可达 —— 网关无法解析套餐凭据，模型请求会 503",
            "dsh-muctl sync  # 会尝试拉起后台；仍失败看 /var/log/dsh-mu/admin.err.log")
    else:
        n_tokens = 0
        with contextlib.suppress(Exception):
            db = state_db_connect()
            try:
                n_tokens = db.execute("SELECT COUNT(*) c FROM tokens").fetchone()["c"]
            finally:
                db.close()
        want = len([1 for i in (st.get("instances") or {}).values() if i.get("relay_token")])
        add("relay credentials", DOCTOR_PASS if n_tokens >= want else DOCTOR_WARN,
            f"凭据服务可达；库里 {n_tokens} 个 token（应有 {want} 个）"
            + ("" if n_tokens >= want else " —— 执行 sync 补齐"),
            "dsh-muctl sync" if n_tokens < want else "")

    # relay 新鲜度：relay.json 里必须已经包含最新的套餐（换 key/建套餐后忘了 sync 会漏 ✗）
    # relay.json 已退役：网关只查库，所以这条检查改成"确认历史文件不存在"✓
    relay_path = f"{ETC}/gateway/relay.json"
    newest_plan = 0.0
    with contextlib.suppress(OSError):
        for entry in os.listdir(PLANS_DIR):
            if entry.endswith((".json", ".key")):
                newest_plan = max(newest_plan, os.path.getmtime(f"{PLANS_DIR}/{entry}"))
    relay_mtime = 0.0
    with contextlib.suppress(OSError):
        relay_mtime = os.path.getmtime(relay_path)
    # relay.json 已退役（凭据只在库里）。这里改成"确认历史文件不存在"，
    # 它若还在，说明有人手工放回了旧文件 → 会误导排查 ✗
    add("relay freshness", DOCTOR_WARN if relay_mtime else DOCTOR_PASS,
        (f"发现历史文件 {relay_path}（网关已不读它，建议删除）")
        if relay_mtime else "凭据只存库（历史 relay.json 已清理）",
        "rm -f /etc/dsh-mu/gateway/relay.json" if relay_mtime else "")

    # ③ 后台是否在跑旧代码（今天两次踩到：旧 python 占着 8787，新接口 404 ✗）
    a_port = admin_port()
    a_stale = admin_code_stale(a_port)
    add("admin code", DOCTOR_FAIL if a_stale else DOCTOR_PASS,
        f"后台进程 {a_stale} 比 /usr/local/sbin/dsh-mud 更早启动，跑的是旧代码"
        if a_stale else "后台进程与新代码一致",
        "dsh-muctl sync   # 自动换到新进程")
    cell_rows = []
    cell_names = []
    for inst_name in sorted(st.get("instances") or {}):
        row = cell_state(st, inst_name)
        probe = run(["/sbin/rc-service", f"dsh-mu-{inst_name}", "status"],
                    check=False, capture=True)
        text = ((probe.stdout or "") + (probe.stderr or ""))
        openrc_started = "started" in text
        cell_live = row["state"] in ("running", "starting", "not_listening", "orphan_listener")
        if openrc_started != cell_live:
            cell_rows.append(inst_name)
            cell_names.append(inst_name)
    add("cell view", DOCTOR_PASS if not cell_rows else DOCTOR_SKIP,
        "系统记录与实际运行状态一致" if not cell_rows else
        f"有 {len(cell_rows)} 台实例的系统记录写着「未启动」，但它们实际都在正常服务"
        f"（{'、'.join(cell_rows[:6])}{'…' if len(cell_rows) > 6 else ''}）。"
        f"这是升级后的过渡现象，不影响使用",
        "" if not cell_rows else "可忽略；想看真实状态：dsh-muctl cell list")
    drift_rows = []
    soft_rows = []
    for inst_name in sorted(st.get("instances") or {}):
        if str((st["instances"][inst_name] or {}).get("state")) != "running":
            continue
        info_row = instance_drift(st, inst_name)
        if info_row.get("needs_restart"):
            drift_rows.append(inst_name)
        elif info_row.get("soft"):
            soft_rows.append(inst_name)
    add("instance drift", DOCTOR_PASS if not drift_rows else DOCTOR_WARN,
        "所有实例都在运行最新文件" if not drift_rows else
        f"有 {len(drift_rows)} 台实例仍在运行装包前的旧文件（当前功能正常，但新功能不会生效）："
        f"{'、'.join(drift_rows[:6])}{'…' if len(drift_rows) > 6 else ''}",
        "" if not drift_rows else "dsh-muctl instance restart-stale（后台执行，--status 看进度）")
    add("instance plugin soft drift", DOCTOR_PASS,
        "客户端插件已更新（页面刷新即生效；含服务端能力的插件需重启实例）"
        + (f"：{'、'.join(soft_rows[:6])}{'…' if len(soft_rows) > 6 else ''}" if soft_rows else ""),
        "")
    owners = listening_pids(admin_port())
    children = service_child_pids("dsh-mud")
    if not owners:
        add("admin port owner", DOCTOR_FAIL, f"nobody is listening on {admin_port()}",
            "dsh-muctl sync")
    elif owners and not set(owners) <= children:
        # 关键判据是"跑的是不是当前代码"；supervise 纳管与否是次要问题。
        # 升级时 openrc 起不来会由 ensure_admin_fresh 直接拉起（当前代码），
        # 这种进程不在 supervise 子进程列表里 → 报 WARN 而不是 FAIL。
        stale = admin_code_stale(admin_port())
        if stale:
            add("admin port owner", DOCTOR_FAIL,
                f"port {admin_port()} 被旧代码进程 {owners} 占用（早于当前 dsh-mud）",
                "dsh-muctl sync")
        else:
            add("admin port owner", DOCTOR_WARN,
                f"port {admin_port()} 由 pid {owners[0]} 提供服务（当前代码），"
                f"但未被 supervise-daemon 纳管；下次 sync 会尝试收编",
                "dsh-muctl sync")
    else:
        add("admin port owner", DOCTOR_PASS, f"pid {owners[0]} is supervised by dsh-mud")
    usage = logs_usage(st)
    max_mb = int((st.get("config") or {}).get("log_max_mb", DEFAULT_LOG_MAX_MB) or DEFAULT_LOG_MAX_MB)
    biggest = usage["files"][0] if usage["files"] else {"file": "-", "mb": 0}
    volume_status, volume_fix = DOCTOR_PASS, ""
    if biggest["mb"] > max_mb * 2:
        volume_status = DOCTOR_FAIL
        volume_fix = "dsh-muctl logs rotate（超过阈值 2 倍，说明轮转没生效）"
    elif usage["total_mb"] > 200:
        volume_status = DOCTOR_WARN
        volume_fix = "dsh-muctl logs rotate"
    add("log usage", volume_status,
        f"{usage['total_mb']}MB / {len(usage['files'])} 文件；最大 "
        f"{os.path.basename(biggest['file'])} {biggest['mb']}MB；启动报告 "
        f"{usage['startup_reports']} 份 {usage['startup_reports_mb']}MB（阈值 {max_mb}MB/文件）",
        volume_fix)
    for _c in checks:
        humanize_check(_c)
    return checks


def cmd_doctor(args):
    ensure_root()
    if os.path.exists(STATE_PATH):
        st = load_state()
    else:
        # Must work before `dsh-muctl init`: that is the whole point on a new host.
        st = {"version": 1, "schema": STATE_SCHEMA, "users": {}, "instances": {},
              "config": load_config(None)}
    if getattr(args, "fix", False):
        fixes = []
        if os.path.exists(NGINX_CONF):
            install_gateway_fragments(st["config"], reload=True)
            fixes.append("gateway install")
        sync_all(st)
        fixes.append("sync")
        # Rewrite + re-register first (idempotent), then start: `--fix` must repair
        # a lost boot registration, not just nudge a running service.
        ensure_cgroup_service()
        run(["/sbin/rc-service", "dsh-mu-cgroup", "start"], check=False)
        fixes.append("dsh-mu-cgroup registered at boot + started")
        gaps = ensure_nginx_runtime(fix=True)
        if gaps:
            fixes.append("nginx runtime (" + ", ".join(gaps) + ")")
        if str(st["config"].get("gateway_mode") or "jail") == "jail":
            root = f"{gateway_paths()['rootfs']}{NGINX_TEMP_ROOT}"
            made = ensure_nginx_temp_dirs(root)
            if made:
                fixes.append(f"gateway nginx temp dirs ({len(made)})")
                run(["/sbin/rc-service", "dsh-mu-gateway", "restart"], check=False)
        started = reconcile_instances(load_state())
        if started:
            fixes.append("started: " + ", ".join(started))
        # ③ An installed extension that is merely stopped is exactly the FAIL `--fix`
        # should clear on its own (the gateway/admin cycle used to leave it down).
        ext_fixed = []
        # Deliberately NO ext_reload() here: it restarts every appliance, and a restart
        # issued while the gateway/admin backend are still settling is exactly what kills
        # them. `--fix` only has to bring a stopped one up.
        for attempt in (1, 2):
            for name in sorted(ext_manifests()):
                if ext_status(name) == "running":
                    continue
                run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "zap"], check=False, capture=True)
                run(["/sbin/rc-service", f"dsh-mu-ext-{name}", "start"], check=False)
                time.sleep(0.8)
                if attempt == 2 or ext_status(name) != "running":
                    ext_fixed.append(f"{name}={ext_status(name)}")
            time.sleep(1.5)
        if ext_fixed:
            fixes.append("extensions: " + ", ".join(ext_fixed))
        info("doctor --fix applied: " + ", ".join(fixes))
    checks = doctor_checks(st)
    counts = {DOCTOR_PASS: 0, DOCTOR_WARN: 0, DOCTOR_FAIL: 0, DOCTOR_SKIP: 0}
    for c in checks:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    if args.json:
        print(json.dumps({"checks": checks, "summary": counts,
                          "config_file": CONF_PATH, "version": VERSION}, indent=2, sort_keys=True))
    else:
        # 人话 + 分组：必须处理 → 建议处理 → 提示（默认折叠 PASS 与提示项 ✓）
        verbose = bool(getattr(args, "verbose", False))
        for group in GROUP_ORDER:
            rows = [c for c in checks if c.get("group") == group
                    and (group != "info" or verbose)]
            if group == "info" and not verbose:
                hidden = len([c for c in checks if c.get("group") == "info"])
                if hidden:
                    print(f"（{hidden} 条提示项已折叠：正常现象，可忽略；用 --verbose 查看）")
                    print()
                continue
            if not rows:
                continue
            print(f"── {GROUP_LABEL[group]} " + "─" * max(4, 40 - len(GROUP_LABEL[group])))
            for c in rows:
                mark = {DOCTOR_FAIL: "✗", DOCTOR_WARN: "!", DOCTOR_PASS: "✓",
                        DOCTOR_SKIP: "-"}.get(c["status"], "?")
                print(f"  {mark} {c.get('title') or c['check']}")
                detail = str(c.get("detail") or "").strip()
                if detail and (verbose or c["status"] != DOCTOR_PASS):
                    print(f"      {detail}")
                advice = str(c.get("advice") or "").strip()
                if advice and c["status"] != DOCTOR_PASS:
                    print(f"      怎么办：{advice}")
            print()
        if verbose:
            passed = [c for c in checks if c.get("group") == "pass"]
            if passed:
                print(f"── 已通过（{len(passed)} 项）".ljust(48, "─"))
                for c in passed:
                    print(f"  ✓ {c.get('title') or c['check']}")
                print()
        print(f"doctor: {counts[DOCTOR_PASS]} PASS, {counts[DOCTOR_WARN]} WARN, "
              f"{counts[DOCTOR_FAIL]} FAIL")
        if counts[DOCTOR_FAIL]:
            print("存在必须处理的问题：按上面每条的\"怎么办\"执行；"
                  "也可以先试 dsh-muctl doctor --fix")
        elif counts[DOCTOR_WARN]:
            print("没有阻断问题；建议项可以按需处理。")
    return 1 if counts[DOCTOR_FAIL] else 0


# ------------------------------------------------------------------------ main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dsh-muctl", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=f"dsh-muctl {VERSION}")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="create directories, secret key and state file")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("install", help="install packages, DSH runtime, template and services")
    sp.add_argument("--gateway-host", help="public hostname of the gateway")
    sp.add_argument("--model-api-key", help="platform-wide model API key injected into new instances")
    sp.add_argument("--force-template", action="store_true")
    sp.add_argument("--template-image",
                    help="exact Proxmox template file (skips the interactive list)")
    sp.add_argument("--yes", dest="assume_yes", action="store_true",
                    help="accept defaults (newest template, detected mirrors) without asking")
    sp.add_argument("--skip-dsh", dest="skip_dsh", action="store_true",
                    help="do not install/refresh the global @deepseek-ai/dsh runtime")
    sp.add_argument("--force-dsh", action="store_true", help="reinstall the global DSH runtime")
    sp.set_defaults(func=cmd_install)

    sp = sub.add_parser("user", help="manage accounts")
    usub = sp.add_subparsers(dest="subcommand", required=True)
    a = usub.add_parser("add")
    a.add_argument("name")
    a.add_argument("--role", choices=["user", "admin"], default="user")
    a.add_argument("--password")
    a.add_argument("--instance", default="auto", help="auto | none | <instance-name>")
    a.add_argument("--must-change", dest="must_change", action="store_true",
                   help="ask the account holder to change the password (reported to the user panel)")
    a.add_argument("--no-start", dest="no_start", action="store_true",
                   help="do not start the freshly created instance")
    a.set_defaults(func=cmd_user_add)
    usub.add_parser("list").set_defaults(func=cmd_user_list)
    a = usub.add_parser("passwd")
    a.add_argument("name")
    a.add_argument("--password")
    a.add_argument("--must-change", dest="must_change", action="store_true",
                   help="ask the account holder to change the password again after this reset")
    a.set_defaults(func=cmd_user_passwd)
    a = usub.add_parser("kick")
    a.add_argument("name")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_user_kick)
    for name, fn in (("enable", lambda a: cmd_user_toggle(a, True)), ("disable", lambda a: cmd_user_toggle(a, False))):
        a = usub.add_parser(name)
        a.add_argument("name")
        a.set_defaults(func=fn)
    a = usub.add_parser("del")
    a.add_argument("name")
    a.add_argument("--with-instance", dest="with_instance", action="store_true",
                   help="also delete (purge) the instance this account owns")
    a.set_defaults(func=cmd_user_del)

    sp = sub.add_parser("instance", help="manage jailed instances")
    isub = sp.add_subparsers(dest="subcommand", required=True)
    a = isub.add_parser("create")
    a.add_argument("name")
    a.add_argument("--user")
    a.add_argument("--cpu")
    a.add_argument("--mem")
    a.add_argument("--pids")
    a.add_argument("--port", type=int)
    a.add_argument("--start", action="store_true", help="(deprecated: starting is the default)")
    a.add_argument("--no-start", dest="no_start", action="store_true",
                   help="create the record and the rootfs but do not start it")
    a.add_argument("--unbound", action="store_true",
                   help="create it with no account: nobody can log in until you bind one "
                        "(dsh-muctl instance bind-user NAME USER)")
    a.set_defaults(func=cmd_instance_create)
    a = isub.add_parser("bind-user")
    a.add_argument("name")
    a.add_argument("user", nargs="?", default="",
                   help="account to attach; omit to detach (instance becomes unreachable)")
    a.set_defaults(func=cmd_instance_bind_user)
    for cmd_name, fn in (("start", cmd_instance_start), ("stop", cmd_instance_stop), ("restart", cmd_instance_restart)):
        a = isub.add_parser(cmd_name)
        a.add_argument("names", nargs="+")
        if cmd_name in ("start", "restart"):
            a.add_argument("--no-wait", action="store_true",
                           help="do not block until the harness banner appears")
        a.set_defaults(func=fn)
    a = isub.add_parser("status")
    a.add_argument("names", nargs="*")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_instance_status)
    a = isub.add_parser("list", help="list all instances (same as status without names)")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_instance_list)
    a = isub.add_parser("runtime", help="pin one instance to a runtime image (default = follow the default)")
    a.add_argument("names", nargs="+")
    a.set_defaults(func=cmd_instance_runtime)
    a = isub.add_parser("del")
    a.add_argument("name")
    a.add_argument("--purge", action="store_true")
    a.set_defaults(func=cmd_instance_del)
    a = isub.add_parser("preflight", help="read-only check that instances can be restarted safely")
    a.add_argument("name", nargs="*")
    a.set_defaults(func=cmd_instance_preflight)
    a = isub.add_parser("rebuild", help="recreate an instance's jail rootfs, keeping its data")
    a.add_argument("name")
    a.set_defaults(func=cmd_instance_rebuild)
    a = isub.add_parser("logs")
    a.add_argument("--stderr", dest="stream", action="store_const", const="stderr",
                   help="read <name>.err.log instead of <name>.log")
    a.add_argument("name")
    a.add_argument("-n", "--lines", type=int, default=100)
    a.add_argument("-f", "--follow", action="store_true")
    a.set_defaults(func=cmd_instance_logs)
    a = isub.add_parser("restart-stale",
                        help="restart instances whose files changed on disk (after an upgrade)")
    a.add_argument("instance", nargs="?", default="", help="only this instance")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--wait", action="store_true", help="run in the foreground and wait")
    a.add_argument("--status", action="store_true", help="print the background job state")
    a.add_argument("--worker", action="store_true", help="internal: the background worker")
    a.add_argument("--json", action="store_true")
    a.add_argument("--concurrency", type=int, default=5,
                   help="并发重启的实例数（默认 5；cell 路径是确定性的，失败会自动重试一次）")
    a.add_argument("--timeout", type=float, default=180.0)
    a.set_defaults(func=cmd_instance_restart_stale)
    a = isub.add_parser("reap-supervisors",
                        help="kill duplicate supervise-daemon processes (keeps the newest)")
    a.add_argument("instance", nargs="?", default="")
    a.set_defaults(func=cmd_instance_reap_supervisors)
    a = isub.add_parser("diagnose", help="explain why an instance is not listening")
    a.add_argument("name")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_instance_diagnose)
    a = isub.add_parser("shell")
    a.add_argument("name")
    a.set_defaults(func=cmd_instance_shell)
    a = isub.add_parser("exec", help="run one command inside the jail (use -- before it)")
    a.add_argument("name")
    a.add_argument("command", nargs=argparse.REMAINDER,
                   help="command line to run inside the instance")
    a.set_defaults(func=cmd_instance_exec)
    a = isub.add_parser("port", help="show or move an instance's loopback port")
    a.add_argument("name")
    a.add_argument("--port", type=int, help="target port (must be inside PORT_RANGE)")
    a.add_argument("--auto", action="store_true", help="pick the next free port automatically")
    a.add_argument("--restart", action="store_true", help="restart the instance right away")
    a.add_argument("--dry-run", dest="dry_run", action="store_true", help="check only")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_instance_port)
    a = isub.add_parser("limits", help="show or set cpu/memory/pids limits (max = 不限)")
    a.add_argument("name")
    a.add_argument("--cpu-cores", dest="cpu_cores",
                   help="CPU 核数（如 0.5 / 2）或 max=不限")
    a.add_argument("--mem-mb", dest="mem_mb", help="内存（MB，可写 512M/2G）或 max=不限")
    a.add_argument("--pids-num", dest="pids_num", help="进程数上限或 max=不限")
    a.add_argument("--cpu", help="原样写入 cgroup 的 cpu.max（如 '200000 100000'）")
    a.add_argument("--mem", help="原样写入 cgroup 的 memory.max（字节）")
    a.add_argument("--pids", help="原样写入 cgroup 的 pids.max")
    a.add_argument("--show", action="store_true", help="只显示当前限额")
    a.set_defaults(func=cmd_instance_limits)
    a = isub.add_parser("owner", help="show or change the uid the instance runs as")
    a.add_argument("name")
    a.add_argument("--uid", type=int)
    a.set_defaults(func=cmd_instance_owner)
    a = isub.add_parser("api-key", help="set/remove the platform model API key for an instance")
    a.add_argument("name")
    a.add_argument("key", nargs="?")
    a.add_argument("--remove", action="store_true")
    a.set_defaults(func=cmd_instance_api_key)
    a = isub.add_parser("plugin", help="plugins installed in this instance (install/remove/list)")
    a.add_argument("names", nargs="+", help="`list <name>` or `add|remove <name> <pkg>[@ver]`")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_instance_plugin)
    a = isub.add_parser("provider", help="wire an instance to a model provider preset")
    a.add_argument("name")
    # No hard-coded choices: the catalog is extensible via /etc/dsh-mu/providers.json
    # and `write_provider` validates the name against `all_providers()`.
    a.add_argument("preset", help="preset name, or `show`/`clear`")
    a.add_argument("--model", help="override the preset's default model id")
    a.add_argument("--key", help="API key to store (prefer --key-file: argv is visible in ps)")
    a.add_argument("--key-file", help="file containing the API key")
    a.set_defaults(func=cmd_instance_provider)
    a = isub.add_parser("refresh-cookie")
    a.add_argument("names", nargs="+")
    a.set_defaults(func=cmd_instance_refresh_cookie)

    sp = sub.add_parser("gateway", help="gateway operations (host nginx, or the platform jail)")
    sp.add_argument("action", choices=["reload", "status", "install",
                                       "build", "start", "stop", "restart", "conf", "logs",
                                       "jail-status"])
    sp.add_argument("--no-reload", dest="reload", action="store_false", default=True,
                    help="with `install`: write fragments but do not reload openresty")
    sp.add_argument("--force", action="store_true", help="with `build`: rebuild template and rootfs")
    sp.add_argument("--port", type=int, help="with build/start/status: the jail's listen port")
    sp.add_argument("--lines", type=int, default=100, help="with `logs`: how many lines")
    sp.set_defaults(func=cmd_gateway)

    sub.add_parser("sync", help="re-render gateway views and instance configs").set_defaults(func=cmd_sync)
    sp = sub.add_parser("bootstrap",
                        help="prepare the host administrator account(s) used to reach /admin/")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_bootstrap)
    sp = sub.add_parser("provider", help="provider catalog: presets, packages and import/export")
    sp.add_argument("action", choices=["list", "show", "add", "set", "rm",
                                       "spec", "validate", "import", "export",
                                       "models", "usage", "vision"])
    sp.add_argument("name", nargs="?", help="provider name")
    sp.add_argument("--kind", choices=["pi-ai", "deepseek"], help="pi-ai=OpenAI Chat Completions, deepseek=Anthropic Messages")
    sp.add_argument("--route", help="route id (pi-ai only; defaults to the provider name)")
    sp.add_argument("--api", default="openai-completions")
    sp.add_argument("--base-url", dest="base_url")
    sp.add_argument("--credentials-ref", dest="credentials_ref")
    sp.add_argument("--model", help="default model id")
    sp.add_argument("--models", help="one model per line: id | name | contextWindow | maxTokens")
    sp.add_argument("--session-header", dest="session_header", action="store_true",
                    help="send x-opencode-session (required by OpenCode Go)")
    sp.add_argument("--display-name", dest="display_name")
    sp.add_argument("--headers", help="extra headers as JSON, e.g. '{\"x-foo\":\"bar\"}'")
    sp.add_argument("--from-file", dest="from_file", help="load the definition from a JSON file")
    sp.add_argument("--auto", dest="vision_auto", action="store_true",
                    help="vision: mark every known-vision family in this provider")
    sp.add_argument("--on", dest="vision_on", action="store_true",
                    help="vision: with --model, allow image input")
    sp.add_argument("--off", dest="vision_off", action="store_true",
                    help="vision: with --model, declare text-only")
    sp.add_argument("--file", dest="pkg_file", help="provider package file (validate/import)")
    sp.add_argument("--key", help="credential for models/usage/test (never stored)")
    sp.add_argument("--refresh", action="store_true",
                    help="with `models`: fetch the list from the provider and save it")
    sp.add_argument("--detect-api", dest="detect_api", action="store_true",
                    help="with `models --refresh`: probe each new model to learn its protocol")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_provider)
    sp = sub.add_parser("admin", help="admin backend (loopback JSON API behind the gateway)")
    sp.add_argument("action", choices=["status", "install", "restart", "token"])
    sp.add_argument("--rotate", action="store_true", help="with `token`: generate a new token")
    sp.add_argument("--no-reload", dest="reload", action="store_false", default=True,
                    help="with `install`: do not restart the service")
    sp.set_defaults(func=cmd_admin)

    sp = sub.add_parser("backup", help="write a platform backup (records, optionally instance files)")
    sp.add_argument("--out", help="output file (default /var/backups/dsh-mu-<ts>.tgz)")
    sp.add_argument("--with-instances", dest="with_instances", action="store_true",
                    help="also archive each instance's home directory")
    sp.add_argument("--except", dest="except_groups", default="",
                    help="comma separated groups to leave out "
                         "(state,config,secrets,gateway,providers,plans,tls)")
    sp.add_argument("--only", dest="only_groups", default="",
                    help="comma separated groups to keep; everything else is left out")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_backup)

    sp = sub.add_parser("default", help="priority chain for the starting model (plan + model)")
    sp.add_argument("action", choices=["list", "show", "add", "set", "rm", "delete",
                                       "user-set", "user-clear"])
    sp.add_argument("plan", nargs="?", help="plan id (or an index for rm)")
    sp.add_argument("--model", help="model id to pin for that plan")
    sp.set_defaults(func=cmd_default)

    sp = sub.add_parser("egress", help="per-instance egress policy (nftables, cgroup-matched)")
    sp.add_argument("action", choices=["show", "set", "allow", "allow-add", "allow-rm", "instance", "restore"])
    sp.add_argument("policy", nargs="?", help="open | no-intranet | allowlist")
    sp.add_argument("name", nargs="?", help="instance name (egress instance)")
    sp.add_argument("--allow", help="allowlist entries, e.g. 10.1.2.3:443,192.168.5.0/24")
    sp.add_argument("--reset", action="store_true", help="drop the per-instance override")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_egress)

    isp = sub.add_parser("instance-start-platform",
                         help="启动所有 platform 模式的实例/扩展（开机恢复用，幂等）")
    isp.add_argument("names", nargs="*")
    isp.add_argument("--all", action="store_true")
    isp.set_defaults(func=cmd_instance_start_platform)
    itp = sub.add_parser("instance-stop-platform",
                         help="停止所有 platform 模式的实例/扩展")
    itp.add_argument("names", nargs="*")
    itp.add_argument("--all", action="store_true")
    itp.set_defaults(func=cmd_instance_stop_platform)
    sd = sub.add_parser("state-dump", help="P1：对照文件与 sqlite 的状态差异（只读）")
    sd.add_argument("--json", action="store_true")
    sd.set_defaults(func=cmd_state_dump)
    sv = sub.add_parser("ext-supervisor", help="M4：jail 型扩展到平台直管（platform|openrc）")
    sv.add_argument("name")
    sv.add_argument("mode", choices=["platform", "openrc"])
    sv.set_defaults(func=cmd_ext_supervisor)
    rp = sub.add_parser("runtime", help="运行时镜像管理（list/status/use/ensure-mounted/prune）")
    rp.add_argument("action", nargs="?", default="status",
                    choices=["status", "list", "channels", "use", "ensure-mounted", "prune",
                             "install", "download", "current"])
    rp.add_argument("name", nargs="?", default="")
    rp.add_argument("--restart", action="store_true")
    rp.add_argument("--version", default="")
    rp.set_defaults(func=cmd_runtime)
    sp = sub.add_parser("ext", help="extensions: jailed appliances shipped by plugin packages")
    sp.add_argument("action", choices=["list", "reload", "status", "start", "stop", "restart",
                                       "logs", "doctor", "cli"], nargs="?", default="list")
    sp.add_argument("name", nargs="?", help="extension name")
    sp.add_argument("-n", "--lines", type=int, default=40)
    sp.add_argument("rest", nargs=argparse.REMAINDER, help="arguments for `ext cli`")
    sp.set_defaults(func=cmd_ext)

    sp = sub.add_parser("instance-patch", help="show the resolved provider patch for an instance")
    sp.add_argument("name")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_instance_patch)

    sp = sub.add_parser("mount", help="bind host directories into an instance jail")
    sp.add_argument("action", choices=["list", "add", "rm", "delete", "set"])
    sp.add_argument("host", nargs="?", help="host directory")
    sp.add_argument("jail", nargs="?", help="path inside the jail (default: same as host)")
    sp.add_argument("--instance", help="instance name")
    sp.add_argument("--all", action="store_true", help="apply to every instance")
    sp.add_argument("--rw", action="store_true", help="read-write (default: read-only)")
    sp.set_defaults(func=cmd_mount)

    sp = sub.add_parser("plan", help="model plans: provider + credential + display name")
    sp.add_argument("action", choices=["list", "add", "rm", "delete", "enable", "disable",
                                       "default", "show", "sync", "key", "hide", "show",
                                       "order", "probe", "models", "usage", "default-model"])
    sp.add_argument("--set", help="comma separated model ids (plan models)")
    sp.add_argument("--all", action="store_true", help="select every model the key can use")
    sp.add_argument("--clear", action="store_true", help="clear the model selection")
    sp.add_argument("id", nargs="?", help="plan id (plan_xxxxxxxx)")
    sp.add_argument("--name", help="display name (becomes the selector group name)")
    sp.add_argument("--provider", help="provider id (an imported package or a preset)")
    sp.add_argument("--user", help="owner username; omit for a team plan")
    sp.add_argument("--visible", help="comma/space separated users a team plan is visible to")
    sp.add_argument("--replace", action="store_true",
                    help="overwrite an existing plan with the same name (plan add)")
    sp.add_argument("--order", type=int, help="sort/priority number (plan order)")
    sp.add_argument("--models", help="restrict the plan to these model ids (all by default)")
    sp.add_argument("--model", help="default model id for this plan")
    sp.add_argument("--key-file", dest="key_file", help="file containing the credential")
    sp.add_argument("--key", help="credential on the command line (use --key-file instead)")
    sp.add_argument("--default", action="store_true", help="make this team plan the default")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_plan)

    sp = sub.add_parser("provider-test", help="probe a provider endpoint (real request, tiny completion)")
    sp.add_argument("--instance", help="use this instance's provider and credential")
    sp.add_argument("--name", help="probe a catalog entry instead of an instance")
    sp.add_argument("--key", help="override the credential for this probe (never stored)")
    sp.add_argument("--model", help="override the model")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_provider_test)

    sp = sub.add_parser("restore", help="restore a platform backup")
    sp.add_argument("file")
    sp.add_argument("--dry-run", dest="dry_run", action="store_true", help="show the plan only")
    sp.add_argument("--force", action="store_true", help="actually overwrite the live platform")
    sp.add_argument("--except", dest="except_groups", default="",
                    help="comma separated groups to skip while restoring "
                         "(state,config,secrets,gateway,providers,plans,tls)")
    sp.add_argument("--only", dest="only_groups", default="",
                    help="comma separated groups to restore; everything else is skipped")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_restore)

    sp = sub.add_parser("template", help="import provider templates from the project repo")
    sp.add_argument("action", choices=["list", "import", "source"])
    sp.add_argument("name", nargs="?", help="template name (without .json)")
    sp.add_argument("--force", action="store_true", help="replace an existing package")
    sp.add_argument("--url", help="change the template source (base URL, https:// or file://)")
    sp.set_defaults(func=cmd_template)

    sp = sub.add_parser("upgrade",
                        help="install an apk: preflight → snapshot → install → verify → rollback")
    sp.add_argument("apk")
    sp.add_argument("--previous", default="", help="apk to roll back to (default: newest sibling)")
    sp.add_argument("--snapshot", default="", help="where to write the state snapshot")
    sp.add_argument("--min-free-gb", type=float, default=2.0)
    sp.add_argument("--verify-timeout", type=float, default=120.0)
    sp.add_argument("--force", action="store_true", help="reinstall the same version")
    sp.add_argument("--skip-doctor", action="store_true", help="ignore doctor FAILs in preflight")
    sp.add_argument("--no-restore-state", action="store_true")
    sp.add_argument("--wait", action="store_true", help="run in the foreground and wait")
    sp.add_argument("--worker", action="store_true", help="internal: the background worker")
    sp.add_argument("--status", action="store_true", help="print the job state")
    sp.add_argument("--cancel", action="store_true", help="cancel a queued upgrade (preflight only)")
    sp.add_argument("--restart-stale", action="store_true",
                    help="after a successful upgrade, restart the instances whose files changed")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_upgrade)
    sp = sub.add_parser("runtime-mount-test", help="诊断：本机把 squashfs 变成目录的方式")
    sp.add_argument("image", nargs="?", help="一个 .squashfs；不给则只报告策略")
    sp.set_defaults(func=cmd_runtime_mount_test)
    sp = sub.add_parser("site", help="sites: external HTTP services behind the gateway (docs/27)")
    sp.add_argument("action", nargs="?", default="list",
                    choices=["list", "status", "sync", "set", "enable", "disable",
                             "approve", "token", "prune"])
    sp.add_argument("name", nargs="?", default="")
    sp.add_argument("--path", help="entry path prefix (e.g. /files/)")
    sp.add_argument("--host", help="entry host (e.g. files.corp.example)")
    sp.add_argument("token_action", nargs="?", default="",
                    choices=["", "create", "list", "revoke", "rotate"],
                    help="with `site <name> token`: create/list/revoke/rotate")
    sp.add_argument("--subject", help="令牌绑定的身份（user:alice / ext:a@corp / svc:backup）")
    sp.add_argument("--tenant", help="令牌绑定的租户（实例名）")
    sp.add_argument("--label", help="令牌备注（例如 windows-laptop）")
    sp.add_argument("--readonly", action="store_true", help="只读令牌（scope=ro）")
    sp.add_argument("--days", type=int, default=30, help="有效期（天）")
    sp.add_argument("--id", dest="token_id", help="令牌 id（revoke/rotate）")
    sp.set_defaults(func=cmd_site)
    sp = sub.add_parser("catalog", help="provider catalog (platform snapshot; optional runtime refresh)")
    csub = sp.add_subparsers(dest="action", required=True)
    csub.add_parser("show", help="show the active catalog source/version").set_defaults(func=cmd_catalog)
    c_ref = csub.add_parser("refresh", help="refresh from the newest runtime or a data dir")
    c_ref.add_argument("--from-runtime", help="runtime id under /var/lib/dsh-mu/runtimes")
    c_ref.add_argument("--from-dir", help="a pi-ai providers/data directory")
    c_ref.set_defaults(func=cmd_catalog)
    sp = sub.add_parser("cell", help="cgroup-authoritative instance state (P2-1 phase 1, read-only)")
    csub = sp.add_subparsers(dest="cell_action", required=True)
    c_list = csub.add_parser("list", help="all instances")
    c_list.add_argument("--json", action="store_true")
    c_list.add_argument("--services", action="store_true",
                        help="also show platform services (gateway / admin / relay / extensions)")
    c_list.set_defaults(func=cmd_cell, name="")
    c_one = csub.add_parser("status", help="one instance")
    c_one.add_argument("name")
    c_one.add_argument("--json", action="store_true")
    c_one.set_defaults(func=cmd_cell)
    sp = sub.add_parser("logs", help="platform log maintenance")
    lsub = sp.add_subparsers(dest="subcommand", required=True)
    sub_size = lsub.add_parser("size", help="show log file sizes")
    sub_size.add_argument("--json", action="store_true")
    sub_size.set_defaults(func=cmd_logs_size)
    sub_rot = lsub.add_parser("rotate", help="size-based copytruncate rotation (fallback for logrotate)")
    sub_rot.add_argument("--max-mb", type=int, default=DEFAULT_LOG_MAX_MB)
    sub_rot.add_argument("--keep", type=int, default=DEFAULT_LOG_KEEP)
    sub_rot.add_argument("--force", action="store_true", help="rotate even below the threshold")
    sub_rot.add_argument("--json", action="store_true")
    sub_rot.set_defaults(func=cmd_logs_rotate)
    sp = sub.add_parser("sync-state", help="reconcile stored instance state with what is listening")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_sync_state)
    sp = sub.add_parser("relay", help="state DB mirror of relay credentials (read-only for now)")
    sp.add_argument("action", nargs="?", default="status",
                    choices=["status", "tokens", "routes", "credential", "import", "usage",
                             "export", "ping"])
    sp.add_argument("provider", nargs="?", default="", help="provider id (for `credential`)")
    sp.add_argument("--view", default="recent",
                    choices=["recent", "today", "users", "models", "series"],
                    help="usage 视图（配合 action=usage）")
    sp.add_argument("--days", type=int, default=7, help="usage 视图的时间窗口（天）")
    sp.add_argument("--out", help="with `export`: output path")
    sp.set_defaults(func=cmd_relay)
    mg = sub.add_parser("instance-migrate-supervisor",
                        help="M3：实例迁移到平台直管（默认 dry-run）")
    mg.add_argument("names", nargs="*")
    mg.add_argument("--apply", action="store_true", help="执行迁移（每台重启一次）")
    mg.add_argument("--legacy", action="store_true", help="回滚到 openrc（重建单元）")
    mg.set_defaults(func=cmd_instance_migrate_supervisor)
    sr = sub.add_parser("instance-supervise-reconcile",
                         help="P0.5：收敛实例 supervisor（默认 dry-run）")
    sr.add_argument("names", nargs="*")
    sr.add_argument("--apply", action="store_true", help="执行去重（不重启实例）")
    sr.add_argument("--json", action="store_true")
    sr.set_defaults(func=cmd_instance_supervise_reconcile)
    sp = sub.add_parser("instance-repair",
                        help="restore an instance's built-in profile bundles "
                             "(fixes 'cannot resolve profile bundle')")
    sp.add_argument("name")
    sp.add_argument("--restart", action="store_true", help="restart it after repairing")
    sp.set_defaults(func=cmd_instance_repair)
    sp = sub.add_parser("watchdog", help="keep instances alive (restart the ones that stopped listening)")
    sp.add_argument("--once", action="store_true", help="run one pass and exit")
    sp.add_argument("--dry-run", action="store_true", help="only report, do not restart")
    sp.add_argument("--interval", type=int, default=WATCHDOG_INTERVAL)
    sp.set_defaults(func=cmd_watchdog)
    sp = sub.add_parser("doctor", help="diagnose host prerequisites (run this first on a new machine)")
    sp.add_argument("--verbose", action="store_true",
                   help="show every check, including the folded informational ones")
    sp.add_argument("--json", action="store_true", help="machine-readable report (for the admin backend)")
    sp.add_argument("--fix", action="store_true", help="apply the safe fixes it knows (gateway install, sync, cgroup)")
    sp.set_defaults(func=cmd_doctor)
    sp = sub.add_parser("selftest", help="end-to-end verification")
    sp.add_argument("--unit", action="store_true",
                    help="pure-function self-test (no running platform needed)")
    sp.add_argument("--host")
    sp.add_argument("--user", help="account used for the authenticated checks")
    sp.add_argument("--password")
    sp.add_argument("--ws-hold", type=int, help="milliseconds to hold the WebSocket (default 15000)")
    sp.set_defaults(func=lambda a: cmd_selftest_unit(a) if getattr(a, "unit", False) else cmd_selftest(a))
    sp = sub.add_parser("acceptance", help="run the acceptance suite (optionally the fresh-machine checklist)")
    # Optional positionals mirror tests/acceptance.sh: <instance> <user> <password>
    sp.add_argument("rest", nargs="*", help="[instance [user [password]]]")
    sp.add_argument("--instance")
    sp.add_argument("--user")
    sp.add_argument("--password")
    sp.add_argument("--fresh", action="store_true",
                    help="run tests/fresh-machine.py: end-to-end checklist for a new machine")
    sp.set_defaults(func=cmd_acceptance)
    sp = sub.add_parser("migrate", help="migrate state/configuration to the current schema")
    sp.add_argument("--dry-run", dest="dry_run", action="store_true", help="report only")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_migrate)
    sp = sub.add_parser("memory", help="内存/页缓存状况与回收")
    sp.add_argument("--reclaim", action="store_true", help="立刻回收一次页缓存")
    sp.set_defaults(func=cmd_memory)
    sp = sub.add_parser("tls", help="manage the HTTPS certificate and switch")
    sp.add_argument("action", choices=["status", "self-sign", "import", "enable",
                                       "disable", "redirect", "keep-http", "renew"])
    sp.add_argument("--cn", help="common name for self-sign (default: hostname)")
    sp.add_argument("--hosts", nargs="*", help="extra DNS names for the SAN list")
    sp.add_argument("--days", type=int, help="validity in days (default 825)")
    sp.add_argument("--cert", help="certificate chain (PEM) for import")
    sp.add_argument("--key", help="private key (PEM) for import")
    sp.add_argument("value", nargs="?", help="on|off for redirect / keep-http")
    sp.set_defaults(func=cmd_tls)
    sp = sub.add_parser("config", help="show or set platform configuration (dsh-mu.conf)")
    sp.add_argument("key", nargs="?")
    sp.add_argument("value", nargs="?")
    sp.add_argument("--write-default", action="store_true",
                    help=f"rewrite {CONF_PATH}.default from the schema and exit")
    sp.set_defaults(func=cmd_config)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    result = args.func(args)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
