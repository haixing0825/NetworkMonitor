<p align="center">
  <img src="assets/app_icon.png" alt="网哨 Logo" width="88" />
</p>

<h1 align="center">网哨 · 桌面网络监控系统 (NetworkMonitor)</h1>

<p align="center">
  <img src="https://img.shields.io/badge/Version-v4.1.1-0EA5E9?style=flat-square" alt="Version" />
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20Kylin%20OS%20V10-10B981?style=flat-square" alt="Platform" />
  <img src="https://img.shields.io/badge/License-Apache--2.0-6366F1?style=flat-square" alt="License" />
  <img src="https://img.shields.io/badge/Author-%E6%B5%B7%E6%98%9F%20(Haixing)-F59E0B?style=flat-square" alt="Author" />
</p>

一款轻量、免部署服务器、100% 纯内网离线可用的 **跨平台桌面网络监控与个人运维工作台**（支持 Windows 10/11 与银河麒麟 V10 `x86_64` / `arm64`）。支持 Ping / TCP / HTTP(S) / SNMP 实时监测、深色 NOC 监控大屏、SNMP 交换机端口与服务器资源深度采集、网段自动发现、历史趋势曲线、内置排障工具箱，以及企业微信机器人告警与每日巡检报告。

## 核心亮点

- **多协议实时监控**：
  - **Ping**：支持自定义发包数与单包超时，多包自动统计丢包率。
  - **TCP**：端口连通性检测（支持 IPv4 / `[IPv6]:端口`）。
  - **HTTP(S) 网页巡检**：支持页面关键字匹配、单目标超时、自签名证书跳过校验，以及 **HTTPS 证书到期天数自动检测与提前预警**。
  - **SNMP（v1/v2c/v3）深度监控**：内置 **14 套主流与国产信创厂商 OID 模板**（华为 VRP / 华为 iBMC / 华三 / 思科 / 锐捷 / 中兴 / 迈普 / 深信服 / 奇安信网神 / 启明星辰 / 天融信 / 山石网科 / 迪普 / 浪潮曙光 BMC）+ **可视化自定义 OID 模板（`config/custom_oid_profiles.json`）与在线探测测试**；支持运行时长（`sysUpTime`）、交换机端口 UP/DOWN、**实时进/出带宽（Mbps）**、**端口错包/丢包增量告警**、**风扇/电源硬件健康**、**光模块 DDM 收发光功率预警**、**关键端口精准告警**、服务器 CPU / 内存 / 磁盘分区使用率，结构化 `metrics_json` 落库。
- **内置局域网只读 Web 大屏（与本机界面同一套前端）**：
  - 默认关闭；开启后支持自定义监听地址、端口与访问密码/PIN（Cookie Session 鉴权）；仅监听本机（127.0.0.1）时密码可选，监听局域网地址时必须设置密码。
  - 100% 离线自包含（零外部 CDN），严格只读，支持局域网大屏机/浏览器实时查看 NOC 大屏、交互式网络拓扑图（共享本地布局坐标）、设备状态列表与近 7 天故障事件。
- **交换机配置定时备份与 Diff 归档（严格只读）**：
  - 基于纯 Python `paramiko`（兼容老旧交换机 SSH KEX/Cipher 算法），支持创建本机加密保存的可复用「只读 SSH 凭据模板」并按设备绑定。
  - 内置主流/国产厂商只读配置拉取命令模板与写命令安全拦截，支持手动与每日定时备份，仅在配置实质变更时于 `data/config_backups/` 生成新快照，并提供彩色可视化 Diff 对比视图。
- **IP / MAC 终端定位排障工具**：
  - 输入终端 IP 或 MAC，并发扫描已纳管三层设备 ARP 表（`ipNetToMediaTable`）与二层交换机 MAC 转发表（`dot1qTpFdbTable`/`dot1dTpFdbTable`），自动过滤 Trunk / LLDP 上联口与高 MAC 数聚合口，精准定位终端所在的接入交换机、物理接口、VLAN、速率与机柜位置。
- **深色监控大屏（本机窗口与局域网只读大屏同一套界面）**：
  - 圆角 KPI 卡片 + 环形可用率仪表盘（Donut Gauge）+ 24 小时状态热力图。
  - 节点卡片内置 **SNMP CPU/内存水位条**与**交换机端口占比条**，支持分页与自动轮播（`F11` 全屏，`Esc` 返回工作台）。
- **交互式网络拓扑图 & LLDP 邻居发现**：
  - ECharts 渲染（离线打包，不依赖 CDN），自动基于「上游设备」关系生成分层拓扑；支持鼠标拖拽保存布局（`config/topology_layout.json`）、画布平移/缩放、一键自动排版与实时状态/受上游影响染色，点击节点打开设备详情。
  - 内置 **SNMP LLDP 邻居扫描**（`lldpRemTable`），一键发现交换机物理互联并经确认后写入上游依赖与上联口备注。
- **多渠道 Webhook 告警扩展**：
  - 除 **企业微信机器人** 外，原生支持 **钉钉机器人**（可选 HMAC-SHA256 加签）、**飞书机器人**（可选签名校验与交互卡片）及 **自定义 JSON Webhook**（自定义 Headers 与模板变量 `{{title}}`/`{{content}}`/`{{level}}`/`{{target}}`），各渠道独立开关、独立测试与日志脱敏。
- **设备资产台账 & 离线平滑升级**：
  - 支持记录资产编号、机房/机柜/U 位、负责人及维保到期日，提供维保临期预警（工作台提示 + 每日巡检报告）及 **UTF-8 BOM CSV 一键导出**。
  - 配置与 SQLite 数据库内置版本号检查，升级迁移前自动在 `backups/` 目录留存带时间戳备份。
- **统一设备详情中心 & 运维闭环**：
  - 点击任意设备在右侧打开「设备详情」：支持切换 `1h / 6h / 24h` 的 **延迟 / CPU / 内存 / 温度多指标曲线**、实时端口带宽与**一键勾选关键端口**、状态跳变时间线、多行运维备注档案、`Ping / 路由追踪` 实时诊断，以及 `SSH / 远程桌面` 快捷操作（端口测试在「工具」页）。
  - **上游依赖根因抑制**：配置目标「上游设备」后，上游断网自动抑制下游连坐告警并标注 `受上游影响`。
  - **变更割接基线对比**：维护前一键拍基线（含全网状态与交换机 UP 端口），维护后一键输出新增异常与端口回退清单。
  - **故障自动归档 & HTML 运维月报**：按近 7/30 天自动聚合故障事件，支持填写复盘结论，一键导出可打印 HTML 运维报告。
  - **网段 SNMP 自动发现**：并发扫描网段内开启 SNMP 的交换机与服务器，一键勾选导入监控。
- **精准告警闭环与常驻体验**：
  - 连续失败阈值、冷却控制、故障恢复通知、**关联告警抑制（防断网刷屏）**、**慢响应预警**、**SNMP 资源阈值告警**、**HTTPS 证书到期提醒**。
  - 本机声光告警（系统提示音、窗口标题闪烁、托盘气泡）+ **每日定时企业微信巡检报告**（含异常清单、网页巡检进度、证书与高负载提醒）。
  - **单实例防多开**、**Windows 开机自启动（`--autostart` 静默到托盘）**、**托盘红绿灯状态图标**、**高 DPI 高清适配**、**休眠唤醒防误报**、**配置包 ZIP 一键备份与脱敏导出**。

## 运行环境

- **Windows**：Windows 10 / 11（64 位）
- **Linux / 银河麒麟 V10（Kylin OS）**：支持 `x86_64` 与 `arm64`（飞腾 / 鲲鹏）架构，适配 UKUI 桌面环境
- Python 3.10+（推荐 Python 3.13，依赖见 [requirements.txt](requirements.txt)）

## 快速开始

### Windows 从源码运行或打包

界面静态文件 `app/web_static/` 是构建产物、不在仓库里，源码运行和打包前都需要先安装 [Node.js](https://nodejs.org/)（LTS 版本）并构建一次界面：

```powershell
# 1. 构建界面（生成 app/web_static/）
cd frontend; npm ci; npm run build; cd ..

# 2. 安装 Python 依赖并运行（--autostart 只在托盘后台运行）
python -m pip install -r requirements.txt
python -m app.main

# 3. 打包（同样需要先完成第 1 步的界面构建）
python -m PyInstaller --clean --noconfirm build.spec            # 安装版目录 dist/NetworkMonitor/
python -m PyInstaller --clean --noconfirm build_portable.spec   # 单文件便携版 dist/NetworkMonitor-portable.exe
```

### 银河麒麟 V10 / Linux 运行与一键打包 `.deb`

在麒麟系统终端执行：

```bash
# 1. 安装基础依赖（中文字体、ping；源码运行需要 Node.js 构建一次界面）
sudo apt-get update
sudo apt-get install -y python3-venv fonts-noto-cjk iputils-ping
(cd frontend && npm ci && npm run build)   # 生成 app/web_static/

# 2. 直接源码运行（界面在系统浏览器的应用窗口中打开；--autostart 只在托盘后台运行）
python3 -m pip install -r requirements.txt
python3 -m app.main

# 3. 或一键打包独立程序 + 麒麟 .deb 安装包（自动适配 x86_64 / arm64）
chmod +x scripts/build_kylin.sh
./scripts/build_kylin.sh
```

> 麒麟系统特性已原生适配：自动选用系统中文字体（Noto Sans CJK / 文泉驿微米黑）、`flock` 单实例防多开、XDG/UKUI 开机自启动（`~/.config/autostart/`）、桌面 `.desktop` 快捷方式、`mate-terminal`/`ukui-terminal` SSH 直连、Remmina/FreeRDP 远程桌面联动。

打包生成安装版目录 `dist/NetworkMonitor/`（Windows 安装包与麒麟 `.deb` 的内容）以及免安装的单文件便携版 `dist/NetworkMonitor-portable(.exe)`，首次运行会自动创建：

```text
config/targets.json   # 监控目标配置（保存前自动保留 .bak 备份）
config/settings.json  # 系统与告警设置
data/monitor.db       # SQLite 历史记录、巡检批次与告警状态
logs/monitor.log      # 运行日志（2 MB 自动滚动）
```

## 项目架构

程序是一个常驻后台的守护进程（监控、告警、托盘、本机服务），界面是 Vue 3 单页应用，在独立窗口中通过只监听 `127.0.0.1` 的本机服务访问；关闭窗口不影响监控。

```text
app/
├── main.py                     # 入口：分派 --ui-window 窗口子进程、单实例检查（重复启动只唤醒已运行实例的窗口）
├── desktop_app.py              # 默认前端：启动守护进程（监控、托盘、本机/局域网服务），按需打开窗口，退出时有序关闭
├── desktop_shell.py            # 窗口外壳：pywebview 窗口子进程、无 WebView 时回退系统浏览器 --app= 窗口、runtime.json 唤醒
├── window_gate.py              # 窗口门禁自检（--window-gate）：在目标机验证窗口、会话 Cookie 与 CSRF 防护
├── version.py                  # 版本号、作者署名与品牌信息的唯一来源
├── core/
│   ├── assembly.py             # 组装监控核心（配置、数据库、通知、告警、调度）
│   ├── runtime.py              # 无界面的运行时：持有监控状态、本机声光告警，向界面推送事件
│   ├── monitor.py              # 后台独立调度、线程池、休眠唤醒防抖、每日巡检触发
│   ├── alert.py                # 阈值/冷却/恢复、关联告警抑制、资源与证书预警、静默
│   ├── desktop_alert.py        # 本机声光告警的状态切换策略
│   ├── sound.py                # 不依赖窗口的本机告警提示音
│   ├── tray.py                 # 系统托盘与红绿灯状态图标（pystray）
│   ├── daily_report.py         # 企业微信每日巡检报告生成
│   ├── ping_check.py           # Ping 检测与丢包解析
│   ├── tcp_check.py            # TCP 端口检测
│   ├── http_check.py           # HTTP(S) 页面关键字校验与 TLS 证书到期检测
│   ├── snmp_check.py           # SNMP v1/v2c/v3 深度采集、关键端口、端口带宽、网段发现
│   ├── snmp_profiles.py        # 主流与国产信创厂商 OID 模板、自定义 OID 模板加载
│   ├── endpoint_locator.py     # 基于 ARP + MAC 转发表的 IP/MAC 终端定位（过滤上联/Trunk 口）
│   ├── topology.py             # 拓扑图构建、分层自动布局与 LLDP 建议写入
│   ├── ops_reports.py          # 上游依赖根因抑制、割接基线对比、HTML 运维月报
│   ├── assets.py               # 资产台账：维保到期跟踪与 UTF-8 BOM CSV 导出
│   ├── config_backup.py        # 严格只读的交换机 SSH 配置备份、变更归档与 Diff
│   ├── ssh_credentials.py      # 本机加密保存的可复用只读 SSH 凭据模板
│   ├── target_schema.py        # 监控目标数据模型（Web 接口与批量导入共用）
│   ├── target_probe.py         # 保存前的「测试连接」单次探测
│   ├── port_scan.py            # 手动排障用的并发 TCP 端口扫描
│   ├── client_launcher.py      # 调起本机浏览器、SSH 终端与远程桌面客户端
│   └── web_server.py           # 局域网只读服务的登录页、无前端构建时的备用大屏页与安全辅助函数（供 web/ 复用）
├── web/                        # FastAPI 服务层
│   ├── servers.py              # 守护进程内的两个 uvicorn 服务：本机管理服务 + 可选局域网只读服务
│   ├── local_app.py            # 本机管理服务：只监听 127.0.0.1，提供界面静态文件与管理接口
│   ├── local_auth.py           # 本机服务的一次性引导换取会话与 CSRF 校验
│   ├── readonly_app.py         # 局域网只读服务：访问密码登录，只读大屏与状态接口
│   ├── security_shared.py      # 两个服务共用的安全规则（非本机地址必须设密码、登录失败锁定、CSP 等）
│   ├── derived_state.py        # 目标行的根因与预警标注（本机与局域网共用）
│   ├── diag_stream.py          # 实时 Ping / 路由追踪输出流的管理（限制并发数）
│   └── routers/
│       ├── targets.py          # 目标管理、右键菜单与设备详情接口
│       ├── tools_data.py       # 排障工具、故障归档、报告与数据导出接口
│       └── settings_system.py  # 系统设置、通知渠道测试、拓扑布局与本机系统接口
├── web_static/                 # 前端构建产物（frontend/ → npm run build 生成，不纳入版本库）
├── integrations/
│   ├── notifiers.py            # 多渠道 Webhook 告警（企业微信、钉钉、飞书、自定义 JSON）
│   └── wechat.py               # 企业微信机器人推送（含 Webhook 脱敏）
└── utils/
    ├── config.py               # JSON 配置读写（原子写入 + .bak 备份）、首次运行默认值、版本迁移与 ZIP 配置包导入/导出
    ├── database.py             # SQLite 历史存储、每日巡检与大屏数据、状态跳变提取与周期清理
    ├── autostart.py            # 开机自启（Windows 注册表 / Linux XDG）、单实例锁与启动参数解析
    ├── shortcut.py             # 桌面快捷方式创建（Windows .lnk / Linux 与麒麟 .desktop）
    ├── private_files.py        # 仅当前用户可读的文件（引导页、runtime.json）
    ├── proc_env.py             # 以干净的环境变量启动外部程序（ping、ssh 等）
    ├── netutil.py              # 传给外部程序的主机地址合法性校验
    └── logger.py               # 滚动日志初始化

frontend/                       # 界面源码（Vue 3 + TypeScript + Vite + ECharts），构建输出到 app/web_static/
```

## 平台健康

侧边栏「平台健康」页（仅本机窗口可见）汇总监控平台自身是否在正常工作，数据来自 `GET /api/local/platform-health`：

- **采集调度、最近成功时间、存储错误、磁盘余量、最近可用备份、通知失败**：一眼看出监控本身有没有出问题。
- **采集结果分类**：每条检查结果带有 `error_kind`。目标真的不通属于「故障」（`down`），会走原有的告警与恢复流程；本机缺少系统命令（如没有 `ping`）、权限不足、采集器自身出错等无法判断目标状态的情况属于「未知」（`unknown`），页面以中文标签和处理建议逐项列出（例如「缺少系统命令」），数据过期的检查项单独计数为「数据过期」。
- **未知不等于故障**：未知结果既不会开启故障事件，也不会关闭已有故障事件，更不会触发设备告警，避免采集器出问题时刷屏或误报恢复。
- **平台事件与通知**：持续出现的未知会升级为平台事件——同一类采集错误在 120 秒内波及同类型的多个检查项、单个检查项连续多次未知、或大比例检查项持续未知。三类规则按“共因 > 单项 > 大比例”统一去重，同一次故障在聚合窗口内尽量只通知一次：
  - **等待**：其他检查项尚未回报、共因事件仍可能形成时，“大比例”规则、以及同一故障的第二个单项事件最多等待 120 秒；第一个单项事件从不等待。等待由后台每 5 秒检查一次，到期就通知，不依赖新的检测结果；等待期间条件消失则取消。
  - **合并**：共因事件形成时，已经开启的同一故障的单项或大比例事件并入其中，保留首次发生时间、受影响检查项和通知状态，不重复发通知，也不发恢复通知（记录中注明已并入）。因此先收到的可能是“某一项无法采集”，扩大后的范围在「平台健康」页和恢复通知里体现。
  - **什么算同一故障**：错误类型和协议都相同（HTTP 与 TCP 分开），并且新加入的检查项没有在故障开始 120 秒之后还被检测到正常。已受影响的检查项恢复超过 120 秒（按实际检测到的正常时间累计，程序关闭、暂停或休眠的时间不算）就离开该事件，这一点会保存下来，重启后仍然有效；短暂抖动不算离开，也不重复通知。不满足时视为新的情况，会再通知一次：例如某个域名已单独失败数小时，随后 DNS 整体中断，宁可多发一条也不隐瞒。已开启的共因事件同样如此：很久以后才失败（或恢复一段时间后又失败）的检查项不会被它悄悄吸收，数量达到共因条件时会再通知一次。
  - **暂停与休眠**：暂停监控期间只继续补发未送达的通知，不做新的判定；恢复监控或从休眠唤醒后，等待重新计时，检查项要有新的检测结果才会参与任何规则的判定，暂停或休眠之前开始、之后才返回的检测结果不计入；已经开启的事件保持不变，直到有新结果证明恢复。

  页面的「平台事件」分组列出这些事件，进行中的标记为「进行中」，已结束的标记为「已恢复」。事件开启与恢复时都会通过已配置的通知渠道发送消息；恢复通知会注明仍无法采集的检查项；检查项被停用或移除时只关闭事件，不发恢复通知。开启通知未送达时约每分钟重试一次（不依赖新的检测结果），是否送达记录在数据库中，程序重启后仍会继续重试（重启后第一次重试在约一分钟后）。每条通知都在即将发送时才确认：事件已经结束或并入共因事件的，不再补发它的开启通知；开启通知正在发送时，恢复通知会等它有结果再发。开启通知已送达而恢复通知失败时，恢复通知同样每分钟重试、重启后继续，最长 24 小时，同一故障再次出现或由其他事件通知时取消；若开启通知从未送达，恢复消息中会注明，且只尝试一次。通知按“至少一次”设计：渠道已收到但超时未确认，或程序恰好在发送后、记录前退出时，同一条消息可能重复。通知由单独的后台线程逐条发送，渠道卡住不影响检测和设备告警。
- **内网基准点**：在目标的编辑面板勾选「作为内网基准点」，需要至少 2 个已启用的基准点。只有基准点的检测结果为「无响应」（`down`）才计入；基准点结果为「未知」时该规则不会触发。所有基准点都无响应时，视为本机网络或出口异常，暂缓其他设备的外部通知（本机声光告警照常）并产生一条平台事件，基准点恢复后自动关闭。

## 升级与回退

升级到包含数据库或配置结构变更的新版本时，网哨在启动时自动保护你的数据：

1. **升级前检查**：确认数据目录可写、磁盘空间足够（约需现有数据的 2.2 倍）、数据不是来自更新版本的网哨；任何一项不满足都会停止启动并给出中文提示，原有数据不做任何改动。空间不足时，提示中会列出以前升级留下的备份及其大小，可自行确认后删除（程序不会自动删除）。升级期间会弹出“正在升级数据”的提示，数据量大时需要数分钟，请勿关闭程序；此时再次启动网哨会提示稍候。
2. **带校验的备份**：升级前把配置与数据库逐字节备份到 `data/backups/pre-upgrade-<版本>-<时间>/`，并写入 `manifest.json`（含备份范围和每个文件的 sha256）；数据库已是当前版本、只有配置需要升级时，只备份配置，恢复时也只恢复配置；备份读回校验通过、目录写完整后才会生效。
3. **在副本上迁移，中断后可续做**：备份校验通过后，网哨先在 `data/upgrade-state.json` 写入升级记录（所用备份、原库指纹、当前阶段），之后每完成一步就更新一次，全部完成后才删除它。数据库迁移先在副本上完成并核对各表行数，通过后才替换原文件，随后在同一流程中升级配置文件。迁移中途失败或进程被终止时：如果数据库还没有替换，原数据保持不变，下次启动时上次留下的迁移副本和未完成的备份会在检查磁盘空间之前计为可用空间并自动清理；如果已有一份与当前数据完全一致且校验通过的备份，会直接复用它而不再重新备份（此时只需约 1.2 倍空间），然后重试迁移。如果数据库已经替换，下次启动会先确认当前数据库逐字节就是本次升级生成的那一份、配置文件没有被别的程序改过，再按升级记录从中断处继续，不再重新备份，只需要剩余步骤（配置升级）所需的空间。升级记录无法读取、记录中的备份校验不通过、或当前数据与记录对不上时（版本号相同但内容不同也算），网哨不会自行猜测，而是停止启动，保留数据库、配置、备份和升级记录，并提示所用的备份、`--restore-pre-upgrade` 恢复方法，以及确认要保留当前数据时的做法。
4. **一键恢复**：先完全退出网哨（包括托盘图标），再执行 `--restore-pre-upgrade`，即可撤销最近一次升级。每次升级完成后，实际使用的备份（无论新建还是复用）会记录在 `data/upgrade-last.json`，默认恢复以它为准，而不是按时间挑最新的一份；该备份丢失、损坏或内容被换过时会停止并列出其他备份，不会自动改用别的备份。当前数据如果不是那次升级留下的（例如手动放回过旧数据库或旧配置），默认恢复也会停止而不是覆盖，确认后可明确指定目录。恢复中途断电或被终止时，下次启动会停止并要求重新执行恢复，不会带着新旧混合的数据运行：

Windows 安装版示例（便携版与 Linux 的命令名见 [docs/ROLLBACK.md](docs/ROLLBACK.md)）：

```powershell
NetworkMonitor.exe --restore-pre-upgrade                # 撤销最近一次升级
NetworkMonitor.exe --restore-pre-upgrade <备份目录>      # 指定某一份备份
```

恢复前会重新校验备份中每个文件的 sha256，校验失败则不改动当前数据。各安装方式的命令、备份位置与注意事项见 [docs/ROLLBACK.md](docs/ROLLBACK.md)。

## 自动化测试

一键运行全部检查（环境、语法编译、ruff 静态检查、全部单元测试、端到端冒烟测试），最后汇总结果：

```powershell
python scripts/run_all_checks.py                # 默认全部检查
python scripts/run_all_checks.py --no-smoke     # 跳过端到端冒烟测试
python scripts/run_all_checks.py --with-build   # 额外检查 PyInstaller 打包（较慢）
```

- 冒烟测试会在临时目录中用独立配置真实启动程序，监控指向程序自身的 Ping / TCP / HTTP 目标，确认它们经过检测、入库后，Web 接口中全部显示为正常。不会读写你的真实配置。
- Linux 没有图形界面时，脚本会自动使用 `xvfb-run`（需先 `apt install xvfb`）。
- 每个阶段的完整输出保存在 `test-reports/<时间>/` 下；有任何一项失败时退出码为 1。

只跑单元测试：

```powershell
python -m unittest discover -s tests -v
```

## 安全说明

- 企业微信 Webhook `key` 与 SNMP `community` 均不会写入日志，异常信息自动脱敏。
- 在「数据与报告 → 配置包备份与恢复」中选择「脱敏导出」，可去除 Webhook、Community 等全部密钥与密码，便于安全分享或迁移。
- 公开源码不包含任何个人敏感联系方式；如需在内部自用版本「关于」弹窗中显示维护人联系方式，可在启动或打包环境中通过 `NETMON_CONTACT` 环境变量按需注入。

## 作者与版权声明

- **作者 / 维护者**：海星 (Haixing)
- **项目主页**：[github.com/haixing0825/NetworkMonitor](https://github.com/haixing0825/NetworkMonitor)
- **开源协议**：本项目采用 [Apache License 2.0](LICENSE) 开源协议，二次分发或衍生作品请保留 [LICENSE](LICENSE) 与 [NOTICE](NOTICE) 中的原作者署名与版权声明。
- `Copyright (c) 2026 海星 (Haixing)`
