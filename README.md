<p align="center">
  <img src="assets/app_icon.png" alt="网哨 Logo" width="88" />
</p>

<h1 align="center">网哨 · 桌面网络监控系统 (NetworkMonitor)</h1>

<p align="center">
  <img src="https://img.shields.io/badge/Version-v4.0.1-0EA5E9?style=flat-square" alt="Version" />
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
- **内置局域网只读 Web 大屏（纯 Python 标准库）**：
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
  - ECharts 渲染（离线打包，不依赖 CDN），自动基于「上游设备」关系生成分层拓扑；支持鼠标拖拽保存布局（`config/topology_layout.json`）、画布平移/缩放、一键自动排版与实时状态/受上游影响染色，双击节点直达「设备详情中心」。
  - 内置 **SNMP LLDP 邻居扫描**（`lldpRemTable`），一键发现交换机物理互联并经确认后写入上游依赖与上联口备注。
- **多渠道 Webhook 告警扩展**：
  - 除 **企业微信机器人** 外，原生支持 **钉钉机器人**（可选 HMAC-SHA256 加签）、**飞书机器人**（可选签名校验与交互卡片）及 **自定义 JSON Webhook**（自定义 Headers 与模板变量 `{{title}}`/`{{content}}`/`{{level}}`/`{{target}}`），各渠道独立开关、独立测试与日志脱敏。
- **设备资产台账 & 离线平滑升级**：
  - 支持记录资产编号、机房/机柜/U 位、负责人及维保到期日，提供维保临期预警（工作台提示 + 每日巡检报告）及 **UTF-8 BOM CSV 一键导出**。
  - 配置与 SQLite 数据库内置版本号检查，升级迁移前自动在 `backups/` 目录留存带时间戳备份。
- **统一设备详情中心 & 运维闭环**：
  - 双击任意设备打开「设备详情中心」：支持切换 `1h / 6h / 24h` 的 **延迟 / CPU / 内存 / 温度多指标曲线**、实时端口带宽与**一键勾选关键端口**、状态跳变时间线、多行运维备注档案，以及 `Ping / 路由追踪 / 端口测试 / SSH / RDP` 快捷排障栏。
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

```powershell
python -m pip install -r requirements.txt
python -m app.main

# 打包单文件 EXE
python -m PyInstaller --clean --noconfirm build.spec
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

```text
app/
├── main.py                     # 入口（高 DPI、单实例互斥、--autostart 静默托盘）
├── core/
│   ├── monitor.py              # 后台独立调度、线程池、休眠唤醒防抖、日报触发
│   ├── alert.py                # 阈值/冷却/恢复、关联告警合并、资源与证书预警、静默
│   ├── desktop_alert.py        # 本机声光告警策略
│   ├── daily_report.py         # 企业微信每日巡检报告生成
│   ├── ping_check.py           # Ping 检测与丢包解析
│   ├── tcp_check.py            # TCP 端口检测
│   ├── http_check.py           # HTTP(S) 页面校验与 TLS 证书到期检测
│   ├── snmp_check.py           # SNMP 采集、端口实时带宽、并发网段发现
│   └── port_scan.py            # 并发 TCP 端口扫描
├── gui/
│   ├── main_window.py          # 个人运维工作台主窗口与右键排障联动
│   ├── monitor_wall.py         # Canvas 重绘深色监控大屏与分页轮播
│   ├── dashboard.py            # 数据概览面板与巡检底栏
│   ├── config_dialog.py        # Tab 化系统设置、目标编辑（含测试连接）、批量导入
│   ├── snmp_dialogs.py         # SNMP 设备详情窗（端口/带宽/磁盘）与网段发现窗
│   ├── diagnostics_dialogs.py  # 历史延迟曲线/故障时间线、实时 Ping/Tracert 诊断窗
│   ├── port_test_dialog.py     # 手动端口测试工具
│   ├── tray.py                 # 系统托盘与红绿灯图标
│   └── theme.py                # 工作台视觉主题
├── integrations/
│   └── wechat.py               # 企业微信机器人推送（含 Webhook 脱敏）
└── utils/
    ├── config.py               # JSON 原子写入、备份与 ZIP 配置包导入/导出
    ├── database.py             # SQLite 历史存储、状态跳变提取与周期清理
    ├── autostart.py            # Windows 开机自启注册表与单实例互斥锁
    ├── shortcut.py             # 桌面快捷方式创建
    └── logger.py               # 滚动日志初始化
```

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
- 通过「文件 → 备份配置包 (ZIP)」导出配置时，可选择自动清除 Webhook 与 Community 敏感字段，便于安全分享或迁移。
- 公开源码不包含任何个人敏感联系方式；如需在内部自用版本「关于」弹窗中显示维护人联系方式，可在启动或打包环境中通过 `NETMON_CONTACT` 环境变量按需注入。

## 作者与版权声明

- **作者 / 维护者**：海星 (Haixing)
- **项目主页**：[github.com/mhx2604696547/NetworkMonitor](https://github.com/mhx2604696547/NetworkMonitor)
- **开源协议**：本项目采用 [Apache License 2.0](LICENSE) 开源协议，二次分发或衍生作品请保留 [LICENSE](LICENSE) 与 [NOTICE](NOTICE) 中的原作者署名与版权声明。
- `Copyright (c) 2026 海星 (Haixing)`
