# 网哨 (NetworkMonitor) 项目实施文档

> 本文基于分支 `audit/fixes-and-optimizations` 的实际源码编写，应用版本 `4.0.0`（`app/version.py`）。
> 文中的文件路径都相对仓库根目录，`文件:行号` 表示定义所在位置。凡是代码中找不到的内容，都直接注明“代码中未发现”。

---

## 1. 项目概述与技术栈

### 1.1 项目目标

“网哨”是一款**单机运行、不需要服务器、可在内网离线使用的桌面网络监控与运维工具**，目标平台为 Windows 10/11 和银河麒麟 V10（x86_64 / arm64），见 `README.md`。功能分为四类：

- **监控**：对 Ping、TCP、HTTP(S)、SNMP 目标做周期检测，写入历史记录，并按状态变化发出告警（企业微信、钉钉、飞书、自定义 Webhook，以及本机声光提示）。
- **展示**：Tkinter 工作台、深色监控大屏、网络拓扑图，以及可选的局域网只读 Web 大屏。
- **运维**：交换机配置只读备份与差异对比、IP/MAC 终端定位、LLDP 邻居发现、网段 SNMP 发现、变更前后基线对比、故障归档与 HTML 运维报告、资产台账。
- **报告**：每日巡检报告定时推送。

### 1.2 技术栈

整个项目是**单进程 Python 桌面应用**，没有独立的后端服务。“后端”指 `app/core`、`app/utils` 和 `app/integrations`，“前端”指 `app/gui` 下的 Tkinter 界面，以及 `app/core/web_server.py` 内嵌的 HTML/JS 页面。

| 层 | 技术 | 出处 |
|---|---|---|
| 语言 | Python 3.10+（README 推荐 3.13，CI 使用 3.13） | `README.md`、`.github/workflows/release.yml` |
| 桌面界面 | Tkinter / ttk，大屏和拓扑用原生 Canvas 绘制 | `app/gui/*` |
| 系统托盘 | `pystray` + `Pillow`（动态绘制红绿灯图标） | `app/gui/tray.py` |
| 存储 | SQLite（标准库 `sqlite3`，WAL 模式，不使用 ORM） | `app/utils/database.py` |
| 配置 | JSON 文件（原子写入并保留 `.bak`） | `app/utils/config.py` |
| HTTP 检测 / Webhook | `requests` | `app/core/http_check.py`、`app/integrations/*` |
| SNMP | `pysnmp` 6.2（asyncio 版 hlapi）+ `pyasn1` | `app/core/snmp_check.py` |
| SSH 配置备份 | `paramiko` | `app/core/config_backup.py` |
| 凭据加密 | `cryptography` Fernet + PBKDF2-HMAC-SHA256 | `app/core/ssh_credentials.py` |
| Web 大屏 | 标准库 `http.server.ThreadingHTTPServer`，页面为内联 HTML/CSS/JS，不依赖任何 CDN | `app/core/web_server.py` |
| 打包 | PyInstaller（`build.spec`）、Inno Setup（`installer/NetworkMonitor.iss`）、`dpkg-deb`（`scripts/build_kylin.sh`） | — |
| CI | GitHub Actions：推送 `v*` 标签时构建 Windows 与 Linux x64/arm64 产物并发布 Release | `.github/workflows/release.yml` |
| 中间件（消息队列、缓存服务、反向代理等） | **代码中未发现**。线程间通信只用进程内的 `queue.Queue` | `app/main.py` |

依赖清单（`requirements.txt`）：`requests`、`pystray`、`Pillow`、`pysnmp>=6.2,<7`、`pyasn1`、`paramiko`、`cryptography`、`pyinstaller`。

---

## 2. 系统架构与目录说明

### 2.1 目录职责

| 路径 | 职责 |
|---|---|
| `app/main.py` | 程序入口：声明高 DPI、获取单实例锁、加载配置、组装各对象、启动监控引擎和 Tk 主循环 |
| `app/version.py` | 版本、作者、仓库地址等常量；`resource_path()` 兼容 PyInstaller 的 `_MEIPASS` 资源路径 |
| `app/core/monitor.py` | `MonitorEngine`：调度线程、8 线程的检测池、休眠唤醒防误报、日报和备份的定时触发、网页巡检批次 |
| `app/core/ping_check.py` / `tcp_check.py` / `http_check.py` / `snmp_check.py` | 四种检测实现，都返回统一的结果字典 |
| `app/core/snmp_profiles.py` | 14 套厂商 OID 模板、一套通用模板，以及自定义模板的加载和匹配 |
| `app/core/alert.py` | `AlertEngine`：连续失败阈值、冷却、恢复通知、关联告警合并、上游抑制、维护静默、性能/资源/证书预警 |
| `app/core/desktop_alert.py` | `DesktopAlertPolicy`：每次故障只发一次本机提示和一次恢复提示 |
| `app/core/daily_report.py` | 生成每日巡检报告（企业微信 Markdown，上限 4000 字符） |
| `app/core/ops_reports.py` | 变更基线快照与对比、故障事件归档、HTML 运维报告 |
| `app/core/config_backup.py` | SSH 只读拉取交换机配置、拦截写命令、归一化、SHA256 去重存档、生成 Diff |
| `app/core/ssh_credentials.py` | SSH 凭据模板的加密存储 |
| `app/core/endpoint_locator.py` | 通过 ARP 表和 FDB 转发表定位终端所在的交换机端口 |
| `app/core/topology.py` | 拓扑自动分层布局、拓扑图构建、应用 LLDP 建议（防止成环） |
| `app/core/port_scan.py` | 并发 TCP 端口扫描（上限 1000 个端口） |
| `app/core/assets.py` | 资产台账：维保日期校验、临期预警、导出 CSV |
| `app/core/web_server.py` | 局域网只读 Web 大屏：HTTP 服务、PIN 登录、JSON 接口、内嵌页面 |
| `app/integrations/wechat.py` / `notifiers.py` | 企业微信、钉钉、飞书、自定义 Webhook 渠道，以及多渠道分发 |
| `app/utils/config.py` | `ConfigManager`：配置文件读写、版本迁移、损坏文件备份、ZIP 配置包导入导出 |
| `app/utils/database.py` | `MonitorDatabase`：建表、迁移、读写，以及大屏快照和统计聚合 |
| `app/utils/autostart.py` | 开机自启（Windows 注册表 HKCU Run / XDG autostart）、单实例锁（Windows Mutex / Linux `flock`） |
| `app/utils/shortcut.py` | 创建桌面快捷方式（Windows 用 PowerShell COM 生成 `.lnk`，Linux 生成 `.desktop`） |
| `app/utils/logger.py` | 滚动日志（2 MB × 5 份，UTF-8） |
| `app/utils/netutil.py` | `is_safe_host_argument()`：校验传给外部命令的主机参数，防止命令和参数注入 |
| `app/gui/` | Tkinter 界面，16 个模块，详见第 5 章 |
| `tests/` | `unittest` 测试，共 179 个测试函数 |
| `assets/` | 应用图标（`.ico` / `.png`） |
| `installer/` | Inno Setup 脚本、Windows 版本资源 |
| `scripts/build_kylin.sh` | 麒麟 / Debian 系统一键构建可执行文件和 `.deb` 安装包 |
| `docs/architecture.html` | 静态架构说明页 |

运行时目录由 `ConfigManager` 创建（`app/utils/config.py:186`）。根目录由 `application_root()` 决定：源码运行时是仓库根目录；打包后是 exe 所在目录；如果在 Linux 上该目录不可写，则改用 `$XDG_DATA_HOME/NetworkMonitor`。

```text
config/targets.json            监控目标
config/settings.json           全局设置
config/topology_layout.json    拓扑节点坐标
config/custom_oid_profiles.json 自定义 OID 模板
config/ssh_credentials.json    SSH 凭据模板（密码加密存储）
config/.cred_salt              凭据加密盐（每次安装随机生成）
config/ssh_known_hosts         已信任的交换机 SSH 主机密钥（OpenSSH known_hosts 格式）
config/backups/                配置迁移前的快照
data/monitor.db                SQLite 数据库
data/config_backups/<设备>/     交换机配置快照和 index.json
logs/monitor.log               滚动日志
```

### 2.2 整体架构

```mermaid
flowchart LR
  subgraph Proc["单个 Python 进程"]
    direction LR
    subgraph UI["Tk 主线程"]
      MW["MainWindow<br/>app/gui/main_window.py"]
      WALL["MonitorWallPanel / TopologyPanel / 各类对话框"]
    end
    SCHED["监控调度线程<br/>MonitorEngine._run"]
    POOL["检测线程池 x8<br/>monitor-check"]
    TRAY["托盘线程<br/>pystray"]
    WEB["Web 大屏线程<br/>ThreadingHTTPServer"]
    Q[("event_queue<br/>queue.Queue")]
  end
  CHECK["ping / tcp / http / snmp 检测"]
  DB[("SQLite<br/>data/monitor.db")]
  CFG[("JSON 配置<br/>config/*.json")]
  NOTI["Webhook：企业微信 / 钉钉 / 飞书 / 自定义"]
  NET["被监控设备与站点"]
  BROWSER["局域网浏览器"]

  SCHED -->|提交到期目标| POOL
  POOL --> CHECK --> NET
  POOL -->|save_result| DB
  POOL -->|"result 事件"| Q
  POOL -->|AlertEngine.process| NOTI
  Q -->|"每 200ms 轮询"| MW
  TRAY -->|"tray_show / tray_exit"| Q
  MW -->|get_dashboard_snapshot| DB
  MW -->|保存配置| CFG
  WEB -->|"web_state_provider，3 秒缓存"| DB
  BROWSER -->|"GET /api/*"| WEB
```

### 2.3 模块依赖关系

```mermaid
flowchart TB
  main["app/main.py"] --> cfg["utils/config.py"]
  main --> db["utils/database.py"]
  main --> mon["core/monitor.py"]
  main --> alert["core/alert.py"]
  main --> noti["integrations/notifiers.py"]
  main --> web["core/web_server.py"]
  main --> mw["gui/main_window.py"]
  main --> cb["core/config_backup.py"]
  mon --> checks["ping/tcp/http/snmp_check"]
  mon --> alert
  mon --> db
  mon --> dr["core/daily_report.py"]
  alert --> ops["core/ops_reports.py<br/>find_down_ancestor"]
  noti --> wechat["integrations/wechat.py"]
  checks --> prof["core/snmp_profiles.py"]
  web --> ops
  web --> topo["core/topology.py"]
  web --> assets["core/assets.py"]
  ops --> db
  cb --> cred["core/ssh_credentials.py"]
  mw --> gui["gui/* 各面板与对话框"]
  gui --> loc["core/endpoint_locator.py"]
  gui --> checks
  gui --> net["utils/netutil.py"]
```

---

## 3. 核心业务逻辑详解

### 3.1 启动流程

入口 `app/main.py:42 run()`：

```mermaid
sequenceDiagram
  participant M as main.run
  participant G as SingleInstanceGuard
  participant C as ConfigManager
  participant D as MonitorDatabase
  participant E as MonitorEngine
  participant W as MainWindow
  participant S as WebServer
  M->>M: _enable_high_dpi()（仅 Windows）
  M->>G: acquire()
  alt 已有实例运行
    M-->>M: 弹出“网哨已在运行”提示后退出
  end
  M->>C: ensure_files() / load_settings() / load_targets()
  M->>M: 加载自定义 OID 模板，初始化日志
  M->>D: 建表或迁移，清理过期历史
  M->>M: 创建 MultiChannelNotifier、AlertEngine（state_store=数据库）
  M->>E: 构造引擎（注入定时备份回调）
  M->>S: 构造只读 Web 服务（注入 web_state_provider）
  M->>W: 构造 MainWindow（Tk 主线程）
  M->>S: apply_settings(settings)，开启时监听端口
  M->>E: start()，恢复日报和备份状态后启动调度线程
  opt 带 --autostart 参数
    M->>W: minimize_to_tray()
  end
  M->>M: root.mainloop()
```

### 3.2 检测调度与结果处理

**调度循环**（`app/core/monitor.py:309 _run`）每 0.3 秒执行一轮：

1. **休眠唤醒检测**：如果墙上时钟比上一轮向前跳了 30 秒以上（`WAKE_JUMP_THRESHOLD_SECONDS`），判定刚从休眠中唤醒，暂停检测 20 秒（`WAKE_GRACE_SECONDS`），等网卡就绪，避免误报。
2. **历史清理**：每 24 小时向线程池提交一次 `_run_cleanup`。
3. **定时任务**：每 30 秒检查一次日报和配置备份是否到期（见 3.4）。
4. **派发检测**：遍历 `enabled` 的目标，`interval` 到期的就派发。`_reserve_targets` 在锁内认领目标，正在检测中的目标（`_inflight`）不会被重复提交。

**单次检测**（`monitor.py:485 _check_target`）：

```mermaid
flowchart TD
  A[从线程池取出目标] --> B{check_type}
  B -->|snmp| S["snmp_check.check<br/>v1/v2c/v3、OID 模板"]
  B -->|ping| P["ping_check.check<br/>调用系统 ping 子进程"]
  B -->|http| H["http_check.check<br/>requests + 证书剩余天数"]
  B -->|tcp| T["tcp_check.check<br/>3 秒建连"]
  B -->|其他| X["down：不支持的检测类型"]
  S & P & H & T & X --> R["补上 check_time"]
  R --> DB["database.save_result"]
  DB -->|写库失败| E1["事件带 storage_error<br/>不把结果改成 down"]
  DB --> Q["event_queue.put(result)"]
  E1 --> Q
  Q --> AL["alert_engine.process"]
  AL --> I{属于网页巡检批次?}
  I -->|是| IR["record_inspection_result<br/>发送 inspection_progress / finished 事件"]
  I -->|否| END[结束]
```

关键规则：

- 检测器内部抛出的异常一律记为 `down`，`error_msg` 为异常文本（`monitor.py:528`）。
- 结果先写入事件队列，**然后**才发送 Webhook。这样即使断网导致 Webhook 很慢，本机声光提示也不会被拖住（注释见 `monitor.py:545`）。
- 统一的结果字段：`status`（`up` / `down`）、`latency`（毫秒）、`error_msg`、`detail`，可选 `metrics`（SNMP 结构化指标）和 `tls_days_left`。
- **结果过期规则**（`database.py:762 is_result_stale`）：最近一条结果距今超过 `max(120 秒, interval × 2)` 时，界面显示为 `unknown`。

### 3.3 告警状态机

`AlertEngine.process`（`app/core/alert.py:214`）按以下顺序判断：

1. **上游抑制**：目标为 `down`，且 `parent` 链上有设备也是 `down`（`ops_reports.find_down_ancestor`，能处理环）时，只记日志，不发告警。
2. **维护静默**：目标的 `muted_until` 还没到期时，直接返回（`alert.py:18 is_target_muted`）。
3. **状态更新**（`_reserve_notification`，在锁内执行）：

```mermaid
stateDiagram-v2
  [*] --> 正常
  正常 --> 累计失败: 结果为 down，failures+1
  累计失败 --> 累计失败: failures 未达阈值或仍在冷却
  累计失败 --> 发送故障告警: failures 达到阈值且冷却已过
  累计失败 --> 关联告警: 60 秒内不同目标的故障数达到关联阈值
  发送故障告警 --> 已告警: 发送成功
  发送故障告警 --> 累计失败: 发送失败，下轮重试
  关联告警 --> 已告警
  已告警 --> 发送恢复通知: 结果为 up 且开启恢复通知
  发送恢复通知 --> 正常: 发送成功，计数清零
  发送恢复通知 --> 发送故障告警: 恢复通知发送期间又出现 down，补发故障告警
  累计失败 --> 正常: 结果为 up，计数清零
```

- 阈值和冷却来自 `failure_threshold`（默认 3）和 `cooldown_minutes`（默认 5）。
- 关联告警窗口为 60 秒（`_CORRELATION_WINDOW_SECONDS`），阈值为 `correlation_alert_threshold`，小于 2 时不启用。关联告警冷却期内，单个目标的告警会被压下。
- 持久化：`failures`、`alerted`、`last_alert` 写入 `alert_states` 表，重启后恢复。“正在发送中”这类标记不会被恢复（`alert.py:171`）。
- **在线状态的预警**（`evaluate_performance_warnings`，`alert.py:33`）：慢响应（`slow_warning_threshold_ms`）、SNMP 的 CPU/内存/磁盘/温度阈值、端口错包、光模块收光过低、风扇/电源异常、HTTPS 证书临期（`tls_expiry_warn_days`）。同一目标的预警冷却时间至少 5 分钟。

**本机声光提示**（`app/core/desktop_alert.py`、`app/gui/main_window.py:1008`）：每次故障只提示一次；Windows 上用 `winsound.PlaySound("SystemExclamation")`，其他平台用 `root.bell()`；同时让窗口标题闪烁、托盘图标变色。

**通知分发**（`app/integrations/notifiers.py:268 MultiChannelNotifier`）：对所有开启的渠道依次调用 `send_markdown`，**只要有一个渠道成功就返回 True**。钉钉支持 HMAC-SHA256 加签，飞书支持 v2 签名和卡片消息，自定义 Webhook 支持请求头和 `{{title}}`、`{{content}}`、`{{level}}`、`{{target}}` 模板变量。所有日志和错误信息都会经过 `redact_secrets` 脱敏。

### 3.4 每日巡检报告与定时配置备份

两类任务共用判定函数 `should_send_daily_report`（`monitor.py:49`），各自独立维护“上次执行日期”和“当天已抑制”两个状态。

```mermaid
flowchart TD
  A["每 30 秒：_check_daily_report_due / _check_config_backup_due"] --> B{"抑制标记所属日期 != 今天?"}
  B -->|是| C[清除抑制标记]
  B -->|否| D
  C --> D{"已启用、今天未执行、未被抑制、已过设定时间?"}
  D -->|否| Z[等待下一轮]
  D -->|是| E["先标记今天已抑制，防止重复提交"]
  E --> F[提交到检测线程池]
  F --> G{执行成功?}
  G -->|是| H["写入 app_state：last_daily_report_date 或 last_config_backup_date"]
  G -->|否| I["只记日志，当天不再重试"]
```

- **启动时恢复状态**（`_init_daily_report_state`，`monitor.py:374`）：从 `app_state` 读取上次执行日期。如果今天已经执行过，或者**启动时已过设定时间**，就把当天标记为“已抑制”。也就是说，**晚启动不会补发**当天的日报或备份，要等到次日再按时执行。
- **日报内容**（`app/core/daily_report.py:48 build_daily_report`）：
  - 状态统计、异常清单（最多 20 条）、首次故障时间；
  - 今日网页巡检进度；
  - 证书临期和高负载提醒；
  - 维保临期提醒。

  总长度截断到 4000 字符。发送前如果今天还没开始网页巡检，会先调用 `check_websites_now()` 启动巡检，但报告不等巡检完成。
- **定时备份**：回调为 `app/main.py:70 run_scheduled_config_backup`，读取 SSH 凭据后调用 `backup_targets_batch`。

### 3.5 网页巡检批次

- `MonitorEngine.check_websites_now`（`monitor.py:192`）：为所有启用的 HTTP 目标创建一个巡检批次（`database.create_inspection_run`），然后提交检测，每个任务都带上 `_inspection_run_id`。
- 每个结果通过 `record_inspection_result` 写入 `inspection_items`，并重新计算批次汇总。批次全部完成后发出 `inspection_finished` 事件。
- `retry_inspection_failures`（`monitor.py:220`）只重新检测失败的条目（`prepare_inspection_retry`）。
- 主界面底栏显示巡检进度（`app/gui/dashboard.py:14 inspection_footer_state`），可以导出“今日巡检”（`database.inspection_export_rows`）。

### 3.6 交换机配置只读备份与差异对比

```mermaid
sequenceDiagram
  participant T as 调用方（GUI 或定时任务）
  participant B as backup_targets_batch
  participant C as ssh_credentials
  participant S as fetch_switch_config_ssh
  participant D as 交换机
  participant F as data/config_backups
  T->>B: targets, creds_by_id（4 线程并发）
  B->>C: decrypt_credential_for_session（只在内存中解密）
  B->>S: 地址、账号、厂商模板
  S->>S: validate_readonly_command（检查是否含写命令关键字）
  S->>D: paramiko 连接，用 config/ssh_known_hosts 校验主机密钥
  alt 主机密钥与已信任的不一致
    S-->>B: 认证前拒绝连接（不发送密码），host_key_changed=true
  else 首次连接
    S->>S: 记录主机密钥及其 SHA256 指纹（TOFU）
  end
  S->>D: 密码认证，invoke_shell
  S->>D: 关闭分页命令，再发送查看配置命令
  D-->>S: 配置文本
  B->>F: save_config_snapshot：归一化，计算 SHA256
  alt 与上一份快照内容相同
    F-->>B: changed=false
  else 内容有变化
    F->>F: 写入 时间戳.cfg，原子更新 index.json，统计变更行数
  end
  B-->>T: 每台设备一条结果 ok/changed/error（单台失败不影响整批）
```

- 厂商模板（`config_backup.py:22 VENDOR_BACKUP_COMMANDS`）：

  | 模板键 | 厂商 | 关闭分页命令 | 查看配置命令 |
  |---|---|---|---|
  | `huawei` | 华为 | `screen-length 0 temporary` | `display current-configuration` |
  | `h3c` | 华三 | `screen-length disable` | `display current-configuration` |
  | `cisco` | 思科 | `terminal length 0` | `show running-config` |
  | `ruijie` | 锐捷 | `terminal length 0` | `show running-config` |
  | `zte` | 中兴 | `terminal length 0` | `show running-config` |
  | `maipu` | 迈普 | `more off` | `show running-config` |
  | `hillstone` | 山石 | `terminal length 0` | `show configuration` |
- 写命令拦截（`_FORBIDDEN_WRITE_TOKENS`）：`configure`、`conf t`、`system-view`、`sys `、`write`、`save`、`reboot`、`reload`、`delete`、`erase`、`format`、`reset `、`undo `。
- 归一化（`normalize_running_config`）：去掉 ANSI 控制字符、`---- More ----` 分页残留，以及“最后修改时间”之类每次都会变的行，避免产生无意义的 Diff。
- `read_snapshot_text` 只接受裸文件名，并且必须是普通文件，防止路径穿越。
- **主机密钥校验**（`config_backup.py` 中的 `_trust_on_first_use_policy`、`forget_host_key`）：
  - 采用首次使用即信任（TOFU）：第一次连接某台设备时，把它的主机密钥写入 `config/ssh_known_hosts`，并在日志中记录 SHA256 指纹，供人工与设备核对。
  - 之后每次连接都按这份文件校验。密钥不一致时，paramiko 在认证之前就会抛出 `BadHostKeyException`，所以**密码不会发给冒充者**；这台设备的结果会带上 `host_key_changed`，界面弹出错误提示。
  - 设备确实更换了、或者重新生成了密钥时，在配置备份窗口选中该设备，点击“重置主机密钥信任”，下次备份会重新记录。
  - 多个备份线程同时写这份文件时，会先加锁，重新读取文件、合并后再原子写回。
- **凭据加密**（`app/core/ssh_credentials.py:60`）：
  - 密钥由 PBKDF2-HMAC-SHA256 派生，迭代 120,000 次，输入为 `主机名|登录用户名|NetworkMonitor`，盐为 `config/.cred_salt` 中的 32 字节随机值。
  - 存储格式为 `enc:v1:<Fernet token>`。
  - 换机器、换用户或者盐丢失后，密码会解密为空字符串。

### 3.7 其他运维功能

| 功能 | 核心逻辑 | 源码 |
|---|---|---|
| IP/MAC 终端定位 | 并发读取三层设备的 ARP 表（`ipNetToMediaPhysAddress`）和交换机 FDB（`dot1qTpFdbPort` / `dot1dTpFdbPort`），排除 Trunk、聚合口、备注里写了“上联口”的端口以及 MAC 数量很多的端口，再给接入口排序 | `app/core/endpoint_locator.py:145 rank_endpoint_matches`、`:281 locate_endpoint` |
| LLDP 邻居发现 | 读取 `lldpRemTable` 和 `lldpLocPortTable`，与已纳管目标匹配，生成上联建议；用户确认后写入 `parent`，并检查不会成环 | `app/core/snmp_check.py:1320 discover_lldp_links`、`app/core/topology.py:204 apply_lldp_suggestions` |
| 拓扑图 | 按 `parent` 关系自上而下分层布局（节点 158×64），叠加实时状态和“受上游影响”染色；拖动后的坐标保存到 `topology_layout.json`，Web 大屏也使用这份坐标 | `app/core/topology.py:18`、`:84` |
| 网段 SNMP 发现 | 对候选 IP 并发发送一次 SNMP GET，用 `guess_device_role` 判断设备类型，结果可勾选导入 | `app/core/snmp_check.py:1044` |
| 变更基线对比 | 记录全网状态和关键端口状态，存入 `app_state.maintenance_baseline_json`；维护后输出新增异常和端口变化清单 | `app/core/ops_reports.py:38`、`:62` |
| 故障归档与运维报告 | `get_targets_window_stats` 用 SQL 聚合整个时间窗口的数据，按 down→up 配对生成故障事件，复盘结论存在 `incident_notes`；可导出为可打印的 HTML | `app/core/ops_reports.py:131`、`:210` |
| 资产台账 | 维保日期校验、临期预警、导出带 BOM 的 UTF-8 CSV | `app/core/assets.py` |
| 自定义 OID 模板 | 校验并保存到 `custom_oid_profiles.json`，匹配时优先于内置模板，支持在线测试 | `app/core/snmp_profiles.py:341`、`:477`，`snmp_check.py:1423` |

---

## 4. 后端实现细节

### 4.1 核心类与函数

| 类或函数 | 位置 | 说明 |
|---|---|---|
| `MonitorEngine` | `app/core/monitor.py:81` | `start` / `stop` / `shutdown`、`update_targets`、`check_now`、`check_websites_now`、`retry_inspection_failures` |
| `should_send_daily_report` | `app/core/monitor.py:49` | 判断定时任务是否该执行的纯函数 |
| `AlertEngine` | `app/core/alert.py:144` | `process`、`update_targets_topology` |
| `evaluate_performance_warnings` | `app/core/alert.py:33` | 在线状态下的各类预警 |
| `DesktopAlertPolicy` | `app/core/desktop_alert.py:26` | 本机提示去重 |
| `MultiChannelNotifier` | `app/integrations/notifiers.py:268` | 多渠道分发；`test_single_channel` 用于单渠道测试 |
| `WeChatNotifier` | `app/integrations/wechat.py:15` | 企业微信机器人 |
| `snmp_check.check` / `inspect_device` | `app/core/snmp_check.py:941` / `:970` | 周期检测 / 设备详情的即时采集 |
| `compute_port_error_deltas` | `app/core/snmp_check.py:415` | 计算两次采样间的端口错包增量（处理 Counter32 回绕） |
| `match_vendor_profile` | `app/core/snmp_profiles.py:477` | 根据 sysObjectID / sysDescr 匹配厂商模板 |
| `http_check.check` / `cached_tls_days_left` | `app/core/http_check.py:105` / `:83` | HTTP 检测；证书剩余天数按 host:port 缓存 6 小时 |
| `ping_check.check` | `app/core/ping_check.py:28` | 调用系统 `ping`，包数 1–10，超时 100–10000 毫秒 |
| `tcp_check.check` | `app/core/tcp_check.py:21` | `host:port` 或 `[IPv6]:port`，超时 3 秒 |
| `backup_targets_batch` | `app/core/config_backup.py:364` | 批量备份 |
| `ReadOnlyWebDashboardServer` | `app/core/web_server.py:475` | Web 大屏 |
| `ConfigManager` | `app/utils/config.py:183` | 配置读写 |
| `export_config_bundle` / `import_config_bundle` | `app/utils/config.py:325` / `:351` | ZIP 配置包；导出时可以选择清除敏感字段 |
| `MonitorDatabase` | `app/utils/database.py:27` | 见 4.3 |
| `SingleInstanceGuard` | `app/utils/autostart.py:93` | 单实例锁。Windows 用 `Global\NetworkMonitor_SingleInstance_Mutex_v1`，Linux 用 `/tmp/network-monitor-<uid>.lock` 加 `flock` |

### 4.2 接口清单：局域网只读 Web 大屏

实现在 `app/core/web_server.py:614`（内部类 `_Handler`）。默认不启用。启用后监听 `web_dashboard_host:web_dashboard_port`，默认 `127.0.0.1:8765`。

**鉴权方式**：

- 只有设置了 `web_dashboard_password` 才需要登录，不设密码时所有接口直接放行（`_is_authenticated`）。但**只有监听回环地址时才允许不设密码**：监听 `0.0.0.0`、局域网 IP 或主机名时，`start()` 会拒绝启动，设置对话框也不允许这样保存（`is_loopback_host`）。
- 密码比较使用 `hmac.compare_digest`。
- 登录成功后，服务端在内存中生成会话令牌（`secrets.token_urlsafe(32)`，有效期 12 小时），写入 Cookie `nm_ro_session`（`HttpOnly; SameSite=Lax; Path=/`）。程序重启或修改设置后，所有会话失效。
- 防暴力破解：同一 IP 在 300 秒内输错 5 次，锁定 300 秒，期间返回 429 和 `Retry-After`。
- 所有响应都带 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`。

| 方法 | 路径 | 需要鉴权 | 参数 | 返回 |
|---|---|---|---|---|
| GET | `/api/health` | 否 | — | `{"status":"ok","version":"4.0.0"}` |
| GET | `/login` | 否 | — | 登录页 HTML。未设密码或已登录时 303 跳转到 `/` |
| POST | `/login` | 否 | 表单 `password=...`，请求体不超过 4096 字节 | 成功：303 跳转到 `/` 并设置 Cookie<br/>失败：401 加登录页<br/>被锁定：429<br/>`Content-Length` 不合法：400 `{"error":"bad_request"}` |
| POST | `/logout` | 否 | Cookie | 注销会话，303 跳转到 `/login`，并清除 Cookie |
| GET | `/`、`/index.html` | 是 | — | 大屏单页 HTML（内联 CSS/JS） |
| GET | `/api/overview` | 是 | — | `{version, author, monitoring_running, generated_at, status_counts:{total,up,down,unknown}, availability:"xx.x%"或"--", today_inspection:{...}, warranty_warnings:[...]}` |
| GET | `/api/targets` | 是 | — | 数组，元素字段为 `key,name,address,check_type,device_role,group,parent,status,stale,latency,error_msg,check_time,detail,metrics,asset_tag,location,owner,warranty_until`（白名单 `_SAFE_TARGET_FIELDS`，**不含 community、密钥等敏感字段**） |
| GET | `/api/topology` | 是 | — | `build_topology_graph` 的输出：节点、连线、状态 |
| GET | `/api/incidents` | 是 | — | `build_ops_report_data(days=7)` 的输出：`{generated_at, days, total_targets, overall_availability, total_incidents, targets:[...], incidents:[{target_key,name,address,check_type,started_at,recovered_at,duration_minutes,error_msg,resolution}]}`，缓存 60 秒 |
| 其他 GET | — | 是 | — | 404 `{"error":"not_found"}` |
| 其他 POST、PUT、DELETE | — | — | — | 405 `{"error":"method_not_allowed"}` |

未登录时访问 `/api/*` 返回 401 `{"error":"unauthorized"}`，访问页面则 303 跳转到 `/login`。`/api/*` 共用同一份状态快照，3 秒内不重复获取（`_cached_state`）。

> 除 Web 大屏外，代码中**未发现**其他对外 HTTP 接口，也没有 REST 写接口或 RPC。

### 4.3 数据模型（SQLite）

建表代码在 `app/utils/database.py:77 initialize()`。数据库开启 WAL 模式，`busy_timeout` 为 5000 毫秒，每次操作都新建连接（`_connect`）。`PRAGMA user_version = 3`（`SCHEMA_VERSION`）。从旧版本升级时，先用 SQLite backup API 留一份副本（`_backup_before_migration`）。

**check_history**：检测历史

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK AUTOINCREMENT | |
| target_name / target_addr / check_type | TEXT NOT NULL | 三者组合起来标识一个目标（`target_key` = `name|address|check_type`） |
| status | TEXT NOT NULL | `up` / `down` |
| latency | REAL | 毫秒 |
| error_msg | TEXT | |
| check_time | TEXT NOT NULL | ISO 格式到秒，本地时间，不带时区 |
| detail | TEXT | 旧库通过 ALTER 补加 |
| metrics_json | TEXT | SNMP 结构化指标，旧库通过 ALTER 补加 |

索引：`idx_history_time(check_time)`、`idx_history_target_latest(name, addr, type, id DESC)`、`idx_history_target_time(name, addr, type, check_time)`。

**inspection_runs**：网页巡检批次

字段为 `run_id TEXT PK`、`inspection_type`、`started_at`、`finished_at`、`status`、`target_count`。索引 `idx_inspection_started(inspection_type, started_at DESC)`。

**inspection_items**：巡检条目

主键为 `(run_id, target_key)`，`run_id` 是指向 `inspection_runs` 的外键。字段包括 `target_name`、`target_addr`、`check_type`、`status`、`latency`、`error_msg`、`detail`、`check_time`、`attempts`。索引 `idx_inspection_items_status(run_id, status)`。

**alert_states**：告警状态持久化

字段为 `target_key PK`、`failures`、`alerted`、`last_alert`、`updated_at`。

**app_state**：跨重启保存的键值

字段为 `key PK`、`value`、`updated_at`。已用到的键有：

- `schema_version`
- `last_daily_report_date`
- `last_config_backup_date`
- `maintenance_baseline_json`

**incident_notes**：故障复盘结论

字段为 `incident_id PK`（格式 `<target_key>|<started_at>`）、`resolution`、`updated_at`。

**主要查询方法**：

- `save_result`：写入一条检测结果。
- `get_dashboard_snapshot(targets)`：生成大屏快照，返回 `generated_at`、`status_counts`、`targets`、`exceptions`、`trends`、`hourly_history`、`today_inspection`。
  - 目标集合先写入 TEMP 表，再 JOIN 查询。
  - 每个目标的最新一条结果用 `ORDER BY id DESC LIMIT 1` 获取。
  - 24 小时热力图中已经结束的小时会被缓存，见 `_hourly_rows`。
- `get_targets_window_stats`：用 SQL 统计时间窗口内的次数和平均延迟；SQLite 不低于 3.25 时用 `LAG` 窗口函数提取状态变化。
- `get_target_history`：单个目标的历史。
- `get_first_failures`：当天每个目标的首次故障时间。
- `cleanup_history(days)`：清理过期的历史和巡检批次。
- `export_rows`：导出历史。

### 4.4 配置数据结构

**targets.json**：目标数组。默认字段见 `app/utils/config.py:18 DEFAULT_TARGETS`，补全逻辑见 `app/gui/config_dialog.py:45 normalize_target`。代码中实际读取的字段如下：

| 字段 | 说明 |
|---|---|
| `name`、`address`、`check_type` | `check_type` 取值为 `ping`、`tcp`、`http`、`snmp` |
| `enabled`、`alert_enabled`、`interval` | `interval` 单位为秒，默认 60 |
| `group`、`device_role`、`parent` | `device_role` 取值为 `switch`、`server`、`other`；`parent` 是上游设备名 |
| `http_expected_text`、`http_timeout_seconds`、`http_verify_tls` | HTTP 检测参数 |
| `snmp_port`、`snmp_version`、`snmp_community` | SNMP 基础参数 |
| `snmp_v3_user`、`snmp_v3_auth_proto`、`snmp_v3_auth_key`、`snmp_v3_priv_proto`、`snmp_v3_priv_key` | SNMPv3 参数 |
| `snmp_critical_ports` | 关键端口 |
| `muted_until` | 维护静默到期时间，ISO 格式 |
| `ssh_credential_id`、`ssh_vendor` | 配置备份绑定的凭据和厂商 |
| `asset_tag`、`location`、`owner`、`warranty_until` | 资产台账 |

**settings.json**：完整的默认值见 `app/utils/config.py:61 DEFAULT_SETTINGS`，`CONFIG_VERSION = 3`。第 6.3 节按类别列出。

---

## 5. 前端页面与功能清单

### 5.1 桌面端（Tkinter）

这个项目**没有前端路由框架**。页面切换由 `MainWindow._show_page` 和左侧导航栏完成（`app/gui/main_window.py:260 _build_sidebar`）。

**线程模型**：

- 所有 Tk 调用都在主线程中执行。
- 后台线程（检测池、托盘、各对话框的工作线程）只往 `event_queue` 写事件，或通过 `root.after` 回到主线程。
- 主窗口每 200 毫秒轮询一次事件队列（`_poll_events`）。大屏刷新最多每秒一次（`DASHBOARD_REFRESH_MIN_INTERVAL_SECONDS`）。

**左侧导航与页面**：

| 导航键 | 名称 | 内容 |
|---|---|---|
| `wall` | 监控大屏 | `MonitorWallPanel`（`app/gui/monitor_wall.py:190`）：KPI 卡片、环形可用率、24 小时热力图、节点卡片（CPU/内存水位、端口占比）、分页轮播。F11 全屏，Esc 返回工作台 |
| `overview` | 概览 | `DashboardPanel`（`app/gui/dashboard.py:45`）：统计数字、异常列表、24 小时成功率 |
| `topology` | 网络拓扑 | `TopologyPanel`（`app/gui/topology_panel.py:201`）：拖动、平移、缩放、自动排版，双击打开设备详情 |
| `targets` | 监控目标 | 目标表格，列为名称、分组、地址、类型、设备类型、状态、延迟、时间、错误、详情；支持搜索、分组筛选、右键菜单 |
| `all` / `web` / `network` / `alerts` | 筛选 | 全部目标、网页/设备页面、网络与端口、仅看异常 |

启动时显示哪一页由 `settings.startup_view` 决定，可选 `wall` 或 `workbench`（`main_window.py:173`）。

**菜单入口与对话框**（`main_window.py:188 _build_menu`）：

| 菜单项 | 对话框或动作 | 源码 |
|---|---|---|
| 文件 → 添加监控目标 / 编辑 | `TargetEditDialog`，可在对话框内测试连接 | `app/gui/config_dialog.py:209` |
| 文件 → 批量导入目标 | `BatchImportDialog`，支持 `192.168.1.1-254` 这样的地址段 | `app/gui/config_dialog.py:536` |
| 文件 → 系统设置 | `SettingsDialog`，按标签页组织 | `app/gui/config_dialog.py:623` |
| 文件 → 导出检测历史 / 今日巡检 / 资产台账 CSV | 导出文件 | `main_window.py`、`app/core/assets.py:85` |
| 文件 → 故障归档与运维月报 | `OpsReportDialog` | `app/gui/ops_dialogs.py:118` |
| 文件 → 备份 / 导入配置包 ZIP | `export_config_bundle` / `import_config_bundle` | `app/utils/config.py:325` |
| 工具 → 网络拓扑图 / LLDP 邻居发现 | `TopologyPanel` / `LldpDiscoveryDialog` | `app/gui/topology_panel.py:37` |
| 工具 → IP/MAC 终端定位 | `EndpointLocatorDialog` | `app/gui/locator_dialog.py:12` |
| 工具 → 自定义 SNMP OID 模板 | `CustomOidProfileDialog` | `app/gui/oid_profile_dialog.py:26` |
| 工具 → 交换机配置备份与 Diff 归档 | `SwitchConfigBackupDialog`（三个标签页：备份、历史与 Diff、凭据模板） | `app/gui/config_backup_dialog.py:23` |
| 工具 → 打开 Web 大屏 | 在浏览器中打开当前监听地址 | `main_window.py` |
| 工具 → 变更割接基线对比 | `BaselineCompareDialog` | `app/gui/ops_dialogs.py:22` |
| 工具 → 网段 SNMP 自动发现 | `SnmpDiscoveryDialog` | `app/gui/snmp_dialogs.py:182` |
| 工具 → Ping / 路由追踪 | `NetworkDiagDialog`，实时滚动输出 | `app/gui/diagnostics_dialogs.py:158` |
| 工具 → 端口测试 | `PortTestDialog` | `app/gui/port_test_dialog.py:13` |
| 帮助 → 关于 | `build_about_message` | `app/version.py:24` |
| 双击目标 | `DeviceDetailDialog`：1h / 6h / 24h 指标曲线、SNMP 实时端口、关键端口勾选、状态时间线、运维备注、快捷排障按钮 | `app/gui/device_detail_dialog.py:22` |
| 目标右键菜单 | 编辑、静默 30 分钟 / 2 小时 / 取消、复制、持续 Ping、Tracert、端口测试、SSH、RDP、浏览器打开、复制地址、删除 | `main_window.py:1076` 附近 |

**外部程序联动**（`main_window.py:1304` 附近）：

- SSH：Windows 上执行 `cmd /k ssh <host>`；Linux 依次尝试 `mate-terminal`、`ukui-terminal`、`gnome-terminal`、`x-terminal-emulator`、`xterm`，都找不到时弹窗提示手动执行。
- RDP：Windows 上执行 `mstsc /v:<host>`；Linux 依次尝试 `remmina`、`xfreerdp`。
- 启动前都会用 `is_safe_host_argument` 校验地址。

**托盘**（`app/gui/tray.py:29`）：在守护线程里运行 pystray，图标分三种状态：`ok`（绿）、`alert`（红）、`idle`。托盘菜单通过事件队列让主窗口显示或退出。

**主题和字体**（`app/gui/theme.py`）：`resolve_ui_font` 会依次寻找可用的中文字体，Windows 上找微软雅黑一类，麒麟上找 Noto Sans CJK 或文泉驿。

### 5.2 Web 大屏页面

服务端只返回一个单页 HTML（`_render_dashboard_html`，`app/core/web_server.py:122`），没有路由，靠顶部标签页切换视图：

| 标签页 | DOM 区块 | 数据来源 |
|---|---|---|
| NOC 大屏 | `#view-noc`：KPI 卡片、设备状态墙、当前异常、今日巡检和维保提醒 | `/api/overview`、`/api/targets` |
| 网络拓扑 | `#view-topo`：SVG 绘制，支持平移、滚轮缩放、点击节点查看摘要 | `/api/topology` |
| 设备列表 | `#view-targets`：按关键字搜索，按状态筛选 | `/api/targets` |
| 近期故障 | `#view-incidents`：近 7 天的故障事件 | `/api/incidents` |

交互逻辑（页面内联脚本）：

- `refreshAll()` 用 `Promise.all` 同时请求 4 个接口，每 10 秒执行一次（`setInterval(refreshAll, 10000)`）。
- 任何接口返回 401 都跳转到 `/login`。
- 所有插入页面的文本都经过 `esc()` 做 HTML 转义。
- 状态全部保存在全局对象 `STATE` 中，没有使用前端框架或状态管理库。

---

## 6. 本地开发与部署实施指南

### 6.1 环境要求

- Python 3.10 或更高（CI 使用 3.13）。SQLite 不低于 3.25 时，故障统计走窗口函数；低于 3.25 时走兼容实现。
- Windows 10/11 x64，或者带 `python3-tk` 的 Linux / 银河麒麟 V10。
- Linux 需要：`python3-tk python3-venv fonts-noto-cjk iputils-ping`（`README.md`）。如果要显示托盘图标，桌面需要支持 AppIndicator，或者能用 GTK/Xorg 后端。
- 环境变量：
  - 只有一个：`NETMON_CONTACT`（可选），用于在“关于”对话框中显示联系人（`app/version.py:26`）。
  - Linux 只读安装时会读取 `XDG_DATA_HOME`。
  - **代码中未发现 `.env` / `.env.example`**。`.gitignore` 忽略了 `.env*`，但代码里没有任何地方读取它。
- **代码中未发现 Docker 或 docker-compose 配置**。

### 6.2 安装与启动

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m app.main                                  # 从源码启动
python -m app.main --autostart                      # 启动后直接最小化到托盘（开机自启时使用）
```

第一次启动时会在程序根目录生成 `config/`、`data/`、`logs/`，并写入两个示例目标。

**测试**：

```bash
python -m unittest discover -s tests -v
# 在没有图形界面的 Linux 上需要虚拟显示：
xvfb-run -a python -m unittest discover -s tests
```

### 6.3 配置项说明（`config/settings.json`）

可以在“系统设置”对话框里修改，也可以直接编辑 JSON。缺失的字段在加载时会用默认值补齐。

| 类别 | 配置项（默认值） |
|---|---|
| 通知渠道 | `wechat_enabled`(true) `wechat_webhook`("")<br/>`dingtalk_enabled`(false) `dingtalk_webhook` `dingtalk_secret`<br/>`feishu_enabled`(false) `feishu_webhook` `feishu_secret`<br/>`custom_webhook_enabled`(false) `custom_webhook_url` `custom_webhook_headers` `custom_webhook_template` |
| 告警策略 | `failure_threshold`(3) `cooldown_minutes`(5) `send_recovery_notification`(true) `correlation_alert_threshold`(3) `slow_warning_threshold_ms`(0，表示关闭) `slow_warning_consecutive`(3，**代码中未使用**，见 7.2) |
| 本机提示 | `desktop_alert_enabled` `desktop_alert_sound_enabled` `desktop_alert_flash_enabled`（均为 true） |
| 检测参数 | `ping_count`(1) `ping_timeout_ms`(2000) |
| SNMP 阈值 | `snmp_cpu_threshold`(90) `snmp_mem_threshold`(90) `snmp_disk_threshold`(90) `snmp_temp_threshold`(75) `snmp_port_error_threshold`(10) `snmp_ddm_low_rx_dbm`(-20.0) `snmp_hardware_alert_enabled`(true) |
| 证书与维保 | `tls_expiry_warn_days`(30) `warranty_warn_days`(30) |
| 日报 | `daily_report_enabled`(true) `daily_report_time`("08:00") |
| 定时备份 | `config_backup_enabled`(false) `config_backup_time`("02:30") |
| Web 大屏 | `web_dashboard_enabled`(false) `web_dashboard_host`("127.0.0.1") `web_dashboard_port`(8765) `web_dashboard_password`("") |
| 其他 | `log_level`("INFO") `history_retention_days`(30) `startup_view`("wall") `autostart_enabled`(false) `shortcut_offered`(false) `config_version`(3) |

导出配置包时如果选择清除敏感字段，会清空以下内容（`app/utils/config.py:123`）：

- 设置项：各渠道的 Webhook、Secret、自定义请求头，以及 Web 大屏密码；
- 目标字段：`snmp_community`、`snmp_v3_auth_key`、`snmp_v3_priv_key`。

### 6.4 打包与发布

| 目标 | 命令或流程 | 产物 |
|---|---|---|
| Windows 单文件 exe | `python -m PyInstaller --clean --noconfirm build.spec` | `dist/NetworkMonitor.exe`（无控制台窗口，带图标和版本资源） |
| Windows 安装包 | CI 中自动生成；也可以手动用 Inno Setup 编译 `installer/NetworkMonitor.iss`：按用户安装到 `%LOCALAPPDATA%\NetworkMonitor`，不需要管理员权限，卸载时保留数据 | `release/NetworkMonitor-Setup-4.0.0.exe` |
| 麒麟 / Debian | `./scripts/build_kylin.sh`：创建 `.venv-kylin`，跑测试，PyInstaller 打包，`dpkg-deb` 生成安装包 | `release/network-monitor_4.0.0_<arch>.deb`，安装到 `/opt/network-monitor`，并创建 `/usr/local/bin/network-monitor` 和桌面入口 |
| CI 发布 | 推送 `v*` 标签或手动触发（需填写标签），依次执行：先检查标签与 `APP_VERSION` 一致（`scripts/check_release_version.py`）；Windows 跑测试、构建 exe 并用 Inno Setup 生成安装包；Linux x64/arm64 矩阵先在 xvfb 下跑测试再构建；最后用下载的产物创建或更新 GitHub Release | `.github/workflows/release.yml` |

`build.spec` 的要点：

- 用 `collect_data_files("pysnmp")` 打入 pysnmp 自带的 MIB 文件；
- 按平台加入 pystray 的后端作为隐式导入；
- 隐式导入 `paramiko` 和 `cryptography.fernet`；
- 开启 UPX 压缩。

---

## 7. 代码现状评估与待优化项

> 审查方法：通读源码，跑完整测试套件（179 个测试，在 xvfb 下连续 25 次全部通过），ruff 检查 `F,B,E9,PLE` 规则全部通过，并做了实际启动的冒烟测试。
> 搜索 `TODO`、`FIXME`、`XXX`、`HACK`：**代码中未发现**。

### 7.1 已在本分支修复的问题

这些问题在 `main` 上存在，修复都附带回归测试，具体见本分支的提交记录：

| 级别 | 问题 | 修复位置 |
|---|---|---|
| 高 | 大屏快照把全部目标拼成一长串 OR 条件，目标超过约 1000 个时触发 SQLite 表达式深度上限，直接报错 | `database.py:518`，改为 TEMP 表加 JOIN |
| 高 | 多个线程并发替换 `platform.node`，主机名被永久改掉，导致 SSH 密码解密为空 | `snmp_check.py:113`、`ssh_credentials.py:39` |
| 高 | SSH、RDP、Ping、Tracert 的主机参数可以注入命令或参数（例如 `cmd /k "ssh <host>"`） | `app/utils/netutil.py`，以及各调用处 |
| 高 | Web 大屏 PIN 可以被暴力穷举 | `web_server.py:531`，加入登录失败锁定 |
| 中 | 运维报告每个目标最多读 5000 条记录，“30 天”报告实际只覆盖约 3.5 天 | `ops_reports.py:142`，改为 SQL 全窗口聚合 |
| 中 | 晚启动时立即补发当天日报，并对所有交换机执行 SSH 备份 | `monitor.py:428`、`:467` |
| 中 | 当天日报已发送后重启，备份日期没有恢复，会重复备份 | `monitor.py:374` |
| 中 | 单台设备备份抛出异常时整批中断 | `config_backup.py:382` |
| 高 | 配置备份的 SSH 连接使用 `AutoAddPolicy`，不校验交换机主机密钥，局域网内的中间人可以冒充交换机拿到备份密码。现改为 TOFU：密钥变化时在认证前拒绝连接 | `config_backup.py` 中的 `fetch_switch_config_ssh` |
| 中 | 旧算法兼容函数把 paramiko 5.x 已移除的 SHA1 密钥交换算法和 `ssh-rsa` 也加入了首选列表，遇到只支持这些算法的老交换机时，协商阶段会抛出 `KeyError`。现在只追加 paramiko 实际支持的算法 | `config_backup.py` 中的 `_enable_legacy_ssh_algorithms` |
| 低 | 读取备份快照时可能被路径穿越；`index.json` 非原子写入；`cryptography` 没写进依赖清单；日志级别写错时保存配置会中断 | 见对应提交 |
| 中 | 设备详情的“24 小时”曲线只取最近 400 个点，60 秒间隔下实际只有约 6.7 小时，统计数字也只算了这一段。现在读取完整窗口，只在画图时抽样（保留首尾、每段故障和延迟尖峰） | `database.py` 中的 `downsample_history` |
| 中 | 日报发送失败后当天不再重试。现在失败后每隔 10 分钟重试，当天最多 3 次 | `monitor.py` 中的 `_schedule_report_retry` |
| 中 | HTTP 检测把整个响应体读进内存；响应头没声明 charset 的 UTF-8 中文页面，中文关键字永远匹配不上。现在最多读 2 MB，并按声明的编码或 UTF-8 解码 | `http_check.py` |
| 低 | `slow_warning_consecutive` 配置项没有生效。现在要连续 N 次慢响应才发出预警 | `alert.py` |
| 低 | 定时配置备份占用检测线程池。现在改在独立线程执行，同一时间只允许一个备份 | `monitor.py` 中的 `_launch_scheduled_config_backup` |
| 低 | Web 线程直接读取界面线程的对象。现在只读取主线程发布的副本 | `web_server.py` 中的 `WebStateHolder`、`main.py` |
| 低 | 9 个对话框的后台线程出错后，对话框会一直停在“进行中”；网段 SNMP 发现出错后也收不到“完成”信号。现在统一经过 `run_in_background` 处理 | `app/gui/background.py` |
| 低 | SSH 密码解密失败时，会拿空密码去连设备。现在不发起连接，并给出明确提示 | `ssh_credentials.py`、`config_backup.py` |
| 低 | Web 大屏没有 `Content-Security-Policy`。现在每个响应都带 CSP，页面脚本只能凭每次请求新生成的 nonce 执行；因为页面大量使用内联 `style` 属性，`style-src` 仍需保留 `'unsafe-inline'` | `web_server.py` 中的 `content_security_policy` |
| 低 | Linux 单实例锁放在公共的 `/tmp` 下，加锁失败时悄悄放行，第二次启动还会清空正在运行实例的 PID。现在优先放在 `$XDG_RUNTIME_DIR`，以 `O_NOFOLLOW` 和 0600 打开，失败时记录日志 | `autostart.py` |
| 低 | 日报、备份成功后按完成时的日期记账，跨午夜时会把下一天记为“已执行”。现在按领取任务时的日期记账 | `monitor.py` |
| 维护 | 版本号分散在 5 个文件中。现在有测试逐一核对这 9 处版本号（版本号本身仍需在各文件中手工修改） | `tests/test_version_consistency.py` |
| 中 | Web 大屏可以不设密码就监听 `0.0.0.0`，局域网内任何人都能看到全部设备的地址、拓扑和故障信息。现在监听非本机地址时必须设置密码，否则拒绝启动，设置对话框也会拦下；升级后受影响的用户启动时会看到说明 | `web_server.py` 中的 `is_loopback_host` |
| 低 | 运维报告的“整体可用率”其实是各设备可用率的简单平均，标签容易让人误解为全网加权结果。计算口径保持不变（每台设备权重相同，按采样数加权会被检测间隔短的设备主导），标签统一改为“各设备平均可用率”，报告里加了口径说明 | `ops_reports.py`、`ops_dialogs.py`、`web_server.py` |
| 维护 | 发布流程：新增标签与 `APP_VERSION` 一致性检查；Linux 构建任务改为先跑测试；去掉过期的 `"2.1.0"` 版本兜底值；Windows 任务用 Inno Setup 生成安装包。**这些改动尚未在 GitHub Actions 上实际运行过** | `.github/workflows/release.yml`、`scripts/check_release_version.py` |
| 性能 | 每次刷新快照都要重新聚合 24 小时数据：200 个目标时，每次刷新从 0.73 秒降到 0.03 秒 | `database.py:700 _hourly_rows` |
| 性能 | 每收到一个检测结果就在界面线程重建快照，改为每秒最多刷新一次；Web 接口共用一份状态；HTTPS 证书探测增加缓存 | `main_window.py`、`web_server.py:510`、`http_check.py:83` |

### 7.2 尚未修复的问题

**安全隐患**

| 级别 | 问题 | 位置 | 建议 |
|---|---|---|---|
| 低 | SSH 主机密钥采用 TOFU：**第一次**连接时如果已经被中间人冒充，会把冒充者的密钥记为可信。另外，所用的 paramiko 版本已不再支持只提供 SHA1 密钥交换算法或 `ssh-rsa` 主机密钥的老设备 | `app/core/config_backup.py` | 首次备份后，把日志里记录的指纹与在设备控制台上查到的 SSH 主机密钥指纹逐一核对；需要的话可以增加“预置指纹”功能 |
| 中 | Web 大屏只支持 HTTP，PIN 和会话 Cookie 都是明文传输；Cookie 没有 `Secure` 属性 | `web_server.py:747` | 文档中注明只适合可信网段；也可以考虑可选的 TLS |
| 低 | `/api/health` 不需要鉴权，会暴露版本号 | `web_server.py:650` | 影响很小，可以保持现状 |
| 低 | Webhook 地址和密钥、SNMP community、v3 密钥、Web 大屏密码都以明文存在 `settings.json` / `targets.json` 中。只有 SSH 密码是加密的 | `app/utils/config.py` | POSIX 系统上这些文件已经是 0600，只有属主能读（有测试固定）。要进一步保护，可以复用 `ssh_credentials` 的加密方式，见 `WORKPLAN.md` C4 |
| 低 | SSH 凭据密钥由主机名、登录名和本机盐派生。盐和密文放在同一个 `config/` 目录下，本机上能读这个目录的人都能解密 | `ssh_credentials.py:60` | 属于设计上的取舍。Windows 可以改用 DPAPI，Linux 可以改用 Secret Service |

**潜在 Bug 与功能缺陷**

| 级别 | 问题 | 位置 |
|---|---|---|
| 低 | 在没有 AppIndicator 的纯 X11 桌面上，pystray 的 Xlib 后端遇到中文标题会失败。异常已被捕获，主程序不受影响 | `app/gui/tray.py` |

**硬编码与可维护性**

| 问题 | 位置 |
|---|---|
| 检测线程池大小固定为 8，不能配置 | `app/core/monitor.py:118` |
| TCP 检测超时固定为 3 秒，SNMP 默认超时 3 秒，SSH 备份超时 15 秒，都不能按目标配置 | `tcp_check.py:26`、`snmp_check.py:948`、`config_backup.py:296` |
| 状态过期阈值固定为 `max(120 秒, interval × 2)` | `app/utils/database.py:771` |
| `main_window.py`（约 1570 行）和 `snmp_check.py`（约 1450 行）文件过大，界面逻辑和业务逻辑混在一起 | — |
