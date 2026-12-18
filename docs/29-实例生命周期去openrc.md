# 实例生命周期去掉 openrc（P0 设计）

> 目标：实例的启动、停止、状态、崩溃拉起、开机恢复**只由一个所有者负责**（平台），
> 不再让 openrc 记账参与。解决"进程在跑、openrc 说 stopped"这类长期分叉。
>
> Debian 13（1.9.376）：宿主没有 OpenRC，实例/扩展强制走平台直管；开机恢复改由
> systemd 的 `dsh-mu-instances.service` 触发（见 docs/31）。Alpine 仍沿用 OpenRC 兼容路径。

## 0. 决策记录（2026-11-27 确认）

| 问题 | 决定 |
|---|---|
| 迁移窗口 | 接受"升级时一次性重启全部实例"（约 1–2 分钟，需维护窗口） |
| state.json 位置 | `instances/<name>/state.json`（随实例迁移/删除一起走） |
| 范围 | 包含 jail 型扩展（P0-b）；system 型扩展保持现状（由扩展包自带单元负责） |
| 扩展崩溃策略 | 与实例相同：2s / 5s / 15s / 60s，上限 5 分钟，连续 5 次失败置 degraded |

## 0.1 扩展（P0-b）

jail 型扩展与实例共用同一套启动器与状态机，差异只有三点：

| 项 | 实例 | jail 型扩展 |
|---|---|---|
| 单元名（将被删除） | `dsh-mu-<name>` | `dsh-mu-ext-<name>` |
| cgroup | `/sys/fs/cgroup/dsh-mu/<name>` | `/sys/fs/cgroup/dsh-mu-ext/<name>` |
| state 文件 | `instances/<name>/state.json` | `extensions/<name>/state.json` |

```text
· 平台 fork jail 启动扩展（与实例同一个 dsh-mu-jail 启动器，mode=service）
· watchdog 观察 cgroup.populated；崩溃退避重启（与实例同策略）
· 删除 /etc/init.d/dsh-mu-ext-<name>；开机恢复由 dsh-mu-instances 一并遍历
· system 型扩展（如 smb）不在本项范围：平台仍只读状态，启停由扩展包自己的单元负责
```

## 1. 为什么必须做（实测）

`.61`（2026-11-27，`dsh-muctl instance-supervise-reconcile` dry-run）：

| 实例 | supervisor 数 | openrc | 端口 |
|---|---|---|---|
| caotianyuan / lidian / lishaoxing / liutao / pppsss / temp532 / wenzhaoxing / wukai / xingwang | 0 | stopped | listening |
| dainan | 1 | stopped | listening |

```text
10/10 实例：进程在跑、端口在听，openrc 全部记为 stopped；
9/10 实例连 supervisor 都没了（崩溃不会自动拉起）。
```

客户机 135 上同样存在：4 台重复 supervisor、2 台记账脱节，
手工干预（pkill/zap/start）会制造新的重复 supervisor，出现过两次"越修越坏"。

根因不是某个实例坏了，而是**双重记账**：openrc 记一份、平台记一份，
两者用不同时机写、不同口径判断，任何手工干预都会让它们分叉。

## 2. 目标形态

### 2.1 进程模型

```text
平台（dsh-muctl）           实例进程树
  fork/exec dsh-mu-jail ──► jail ──► node dsh（实例）
  │
  ├─ 写入 state.json（pid、启动时间、runtime、patch hash、cgroup 路径）
  ├─ 把进程放进 /sys/fs/cgroup/dsh-mu/<name>/
  └─ 记录启动日志（与现在同格式）

watchdog（唯一拉起者）
  ├─ 观察 cgroup.populated 与端口
  ├─ 实例意外退出 → 退避重启（2s, 5s, 15s, 60s，上限 5 分钟）
  └─ 记录原因到 instances/<name>/state.json 的 restarts[]（保留最近 20 条）
```

不做的事：

```text
· 不生成 /etc/init.d/dsh-mu-<name>
· 不调用 rc-service start/stop/status（实例层面）
· 不再有 supervise-daemon 参与实例
```

平台自身服务（gateway / watchdog / dsh-mud / cgroup 初始化）仍用 openrc，不在本项范围。

### 2.2 状态来源（唯一）

```text
state.json  ← 平台写（期望状态与历史）
cgroup      ← 内核写（进程是否存在）
端口        ← 探测（服务是否可用）

instance status 只输出这三者：
  STATE   = running | stopped | starting | orphan_listener
  LIVE    = listening | closed
  RUNTIME = 实际在跑的 runtime（来自 /proc/<pid>/mountinfo → loop backing_file）
不再有 OPENRC 列。
```

### 2.3 启停语义

| 操作 | 行为 | 失败处理 |
|---|---|---|
| start | 校验 cgroup 为空 → fork jail → 等端口 → 写 state.json | 端口 120s 未起：杀 cgroup，状态置 failed 并记录 |
| stop | cgroup.kill → 等 populated=0 → 清 state.json 的 pid | 10s 未清空：报告残留 pid 列表 |
| restart | stop → start（同一把锁，串行） | 任一步失败即止，不循环重试 |
| crash | watchdog 发现 populated=0 而 state 期望 running → 退避重启 | 连续 5 次失败：置 degraded，doctor 报警 |

### 2.4 开机恢复

```text
新增一个 openrc 单元 dsh-mu-instances（系统级，不是每实例一个）：
  start(): 遍历 state.json 中期望 running 的实例，串行调用 start
  stop():  遍历同样的实例，串行 stop
开机时由它统一恢复；实例本身不再有独立单元。
```

## 3. 迁移

```text
升级到该版本后，dsh-muctl sync 执行：
  1. 对每个实例：若存在 /etc/init.d/dsh-mu-<name>
       a. rc-service stop（停掉 supervise-daemon）
       b. cgroup.kill 确保进程真没了
       c. rm /etc/init.d/dsh-mu-<name>、rc-update del
  2. 写入 state.json（pid=0，期望 running 的保持 running）
  3. 由 dsh-mu-instances 单元统一拉起
迁移窗口：所有实例会一次性重启（约 1–2 分钟），必须在维护窗口执行。
回滚：保留旧单元生成代码一个版本，dsh-muctl sync --legacy 可重建单元并切回。
```

## 4. 验收矩阵（在 .61 上全部通过才谈客户机）

| # | 场景 | 期望 |
|---|---|---|
| 1 | 新建实例 | 无 /etc/init.d 单元；进程在 dsh-mu/<name> cgroup；端口可访问 |
| 2 | stop → start | 状态、端口、state.json 三者一致；无残留 pid |
| 3 | kill -9 实例主进程 | 30s 内被 watchdog 拉起；restarts[] 有一条记录 |
| 4 | kill 掉 watchdog 再起 | 不影响运行中的实例；重启后恢复观察 |
| 5 | 重启机器 | 所有期望 running 的实例自动恢复；无 openrc 残留 |
| 6 | 重复 start（并发） | 只有一次成功，另一次提示"已在运行" |
| 7 | 升级迁移 | 单元被删除；实例全部恢复；doctor 0 FAIL |
| 8 | doctor | 不再有 openrc 类检查；三方一致检查通过 |
| 9 | 8 小时稳定性 | load/内存无异常增长；无重复进程 |

## 7. 实现状态（2026-11-28 更新）

| 里程碑 | 内容 | 状态 | 验证环境 |
|---|---|---|---|
| M1 | 平台直管启停 + `instances/<name>/state.json` | 完成 | .70（gina） |
| M2 | watchdog 用平台启动器拉起（崩溃恢复） | 完成（kill -9 → ~6s 恢复） | .70 |
| M3 | 迁移命令 `instance-migrate-supervisor`；status 去掉 OPENRC 列 | 完成（新建实例迁移验证：unit 删除、端口 401） | .70 |
| M4 | jail 型扩展切同一启动器（`ext-supervisor <name> platform`） | 完成（ssh 扩展：unit 删除、kill -9 后 watchdog 拉起、socket 正常） | .70 |
| M5 | doctor 三方一致检查 + 开机恢复单元 + 文档 | 完成（新增「平台直管实例状态是否一致」；`dsh-mu-instances` 单元遍历 state.json，停掉 gina 后由该单元恢复 → 401） | .70、.61（升级到 1.9.302，未迁移实例） |

实现要点（与设计一致，另有几处实现时才暴露的细节）：

```text
· 模式开关在**实例/扩展自身**上（instances/<name> 的 supervisor 字段、
  extensions/<name>/platform-supervisor 标记），不是全局 config
  —— config 的键受白名单管理，写进去会被丢弃（实测）
· spawn 直接调用 dsh-mu-jail <name>（单元里是 command_args="<name>"；
  supervise-daemon 自己加的 "--" 不属于参数，早期误加导致 jail 报 instances/--.conf）
· platform 模式下 render_service / render_ext_service **不生成单元并删除旧单元**，
  否则 supervise 会与平台各拉一次（实测 gina 被 SIGTERM）
· watchdog：实例按 per-instance 模式分支（platform 走平台启动器），
  扩展循环不再因为"没有单元"而跳过（这一处是 M4 首个失败点）
· ext_status 在无单元时以 cgroup 判定（platform 扩展的运行状态来源）
```

回滚方式：

```text
实例：dsh-muctl instance-migrate-supervisor --apply 反向无命令；
      改为把 instances/<name> 的 supervisor 字段删掉 → dsh-muctl sync 重建单元 → 重启
扩展：dsh-muctl ext-supervisor <name> openrc
```

上线结果（2026-11-28）：

```text
.70：1 个实例 + ssh 扩展已迁移；kill -9 后 watchdog 拉起；开机恢复单元验证通过
.61：10 个实例全部迁移完成（instance-migrate-supervisor --apply，逐台验证端口 OK）
     · /etc/init.d 下不再有实例单元（只剩平台自身服务与 dsh-mu-demo 遗留）
     · instance status 不再有 OPENRC 列，10/10 running/listening
     · kill -9 temp532 → watchdog 拉起、端口恢复 401
     · dsh-mu-instances 冒烟：停 liutao → 单元 start → done=['liutao','temp532']
     · doctor：89 PASS / 3 WARN / 0 FAIL；「平台直管实例状态是否一致」✓
客户机 135：**已完成迁移**（2026-11-30，1.9.341）
     · 12 个实例：instance-migrate-supervisor --apply，逐台 unit removed + 端口 OK
     · 扩展 smb / ssh：ext-supervisor <name> platform，unit=gone
     · /etc/init.d 下实例单元残留 0；instances_state.supervisor 全部 platform
     · instance status 12/12 running/listening；doctor 96 PASS / 0 FAIL
     · 迁移前后内存：4159 → 3499 MB（同时清理了 9 个孤儿 broker 进程）
```

升级时发现并修复的一个坑：

```text
apk 升级后 watchdog 进程仍在跑旧代码（迁移后它走的是旧的 rc-service 分支，
平台拉起逻辑不生效）→ 新增 restart_stale_watchdog()，sync 时比较
watchdog 进程启动时间与 /usr/local/sbin/dsh-muctl 的 mtime，必要时重启一次。
.61 上实测：sync 打出「watchdog: 进程比当前 dsh-muctl 更旧 → 重启一次」。
```

迁移到 135 时又暴露并修掉的两个问题：

```text
· 迁移"显示成功"但 sqlite 里仍是 openrc、单元被重建（1.9.341）
  原因：迁移只写 state.json 的 instances[].supervisor，而 P3 后
        instance_supervisor_mode() 优先读 sqlite → 旧值把单元又建回来
  修法：迁移/回滚同时写 instances_state.supervisor
· openrc 实例（尚未迁移的机器）状态被误判为 stopped（1.9.336–338）
  原因：状态判定只看 sqlite 的 pid/desired，而 openrc 实例没有 runtime 行
  修法：platform 用 sqlite，openrc 用 cgroup/端口；cell_state 统一走 instance_desired()
```

收尾（1.9.343，2026-11-30）：

```text
· doctor 的「实例守护」不再看 openrc supervise-daemon，改为
  "watchdog 是否在跑 + 平台直管实例由它兜底"（.61 / 135 实测 ✓）
· /etc/init.d/dsh-mu-demo 遗留单元已删除（.61：rc-service stop/zap →
  rc-update del → rm；/etc/init.d 下 dsh-mu-* 剩 9 个平台自身单元）
```

## 8. 迁移运行手册（.61 等生产机器用）

前置检查（只读，任何时间可跑）：

```sh
dsh-muctl instance-supervise-reconcile            # 去重与记账报告
dsh-muctl instance-migrate-supervisor             # dry-run：列出待迁移实例
```

执行（**会重启每台实例一次**，必须在维护窗口）：

```sh
# 0. 备份
cp /var/lib/dsh-mu/state.db /root/upgrade-backup/state.db.$(date +%s)
tar czf /root/upgrade-backup/instances.tgz /etc/dsh-mu/instances
# 1. 逐台迁移（先一台观察，再批量）
dsh-muctl instance-migrate-supervisor <name> --apply
dsh-muctl instance status <name>          # STATE=running / LIVE=listening
dsh-muctl instance-migrate-supervisor --apply
# 2. 验收
dsh-muctl doctor                          # 0 FAIL；「平台直管实例状态是否一致」✓
ls /etc/init.d/ | grep '^dsh-mu-[a-z]'    # 应为空（只剩平台自身服务）
```

回滚（单台）：

```sh
python3 - <<'PY'
import sys; sys.path.insert(0, "/usr/local/lib/dsh-mu/python")
import dshmuctl as m
st = m.load_state(); st["instances"]["<name>"].pop("supervisor", None); m.save_state(st)
PY
dsh-muctl sync            # 重新生成 openrc 单元
dsh-muctl instance restart <name>
```

**为什么还没在 .61 执行**：本次工作是在 .61 上的一个实例里进行的，
迁移会重启全部实例，包括承载当前会话的那一个 —— 会当场中断操作，
因此留到用户确认的窗口执行。.70 上已完成完整演练（见 §7）。

## 5. 风险与对策

```text
风险：启停路径全换，出问题时"实例起不来"比现在更硬。
对策：
  · 先 .61、后客户机；每步都有验收项
  · 保留 --legacy 一个版本（重建 openrc 单元并切回旧路径）
  · 迁移前自动备份 state.db 与 /etc/dsh-mu/instances
  · doctor 增加"平台记账 vs cgroup vs 端口"三方一致性检查

风险：watchdog 成为唯一拉起者，自身挂了就没人拉起。
对策：watchdog 仍由 openrc 监管（平台自身服务不变），并在 dsh-muctl doctor 里检查其存活。
```

## 6. 待定问题（实现前需要确认）

```text
1. 并发 start 的锁：per-instance 文件锁（/run/dsh-mu/<name>.lock）是否够用？
2. 是否需要保留"手工 rc-service 管实例"的兼容入口（只读状态，不可启停）？
```
