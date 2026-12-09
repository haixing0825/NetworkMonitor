# 网哨（NetworkMonitor）后续版本演进路线图

> 当前已发布基线版本：`v3.0.0`（支持 Windows x64 与银河麒麟 V10 `amd64` / `arm64`）
> 本文档用于沉淀 `v3.1` → `v3.2` → `v4.0` 的产品边界、技术选型与阶段交付标准。

---

## 1. 目标场景与设计红线

- **目标运行环境**：30~150 台设备规模的中小型政企**纯内网离线环境**（核心/接入交换机 + 防火墙 + 物理/虚拟服务器 + 少量业务 Web），双端交付 **Windows x64** 与 **银河麒麟 V10（`amd64` / `arm64`）**。
- **100% 离线与零外链**：
  - 不做联网检查更新，避免在纯内网环境中产生无效外联请求或报错。
  - 所有内置网页（HTML 报告、后续局域网只读 Web 大屏）均自包含 CSS/SVG/JS，不依赖任何外部 CDN。
- **平滑离线升级保障**：
  - 配置文件与 SQLite 数据库引入明确的版本号（`schema_version` / `config_version`）。
  - 升级迁移前自动生成带时间戳的备份文件，新增字段均提供向后兼容默认值；确保 Windows 覆盖安装与麒麟 `.deb` 升级不丢配置与历史数据。
- **依赖克制与打包稳定**：
  - `v3.1` 与 `v3.2` 保持零新增重型第三方依赖，UI 继续坚持纯原生 Tkinter + Canvas。
  - `v4.0` 仅因交换机配置备份引入 `paramiko`，需同步通过 Windows x64 + Linux `amd64`/`arm64` CI 打包校验。
- **安全边界**：
  - 所有敏感凭据（Webhook Key / Secret、SNMP Community / v3 密钥、SSH 凭据）严禁写入日志，脱敏配置包导出时自动剔除。
  - SSH 配置备份严格只读拉取配置，绝不执行修改设备配置的写命令。
  - 局域网 Web 大屏默认关闭，开启后严格只读，且支持访问密码/PIN 鉴权。

### 暂不纳入（明确剪枝项）

以下能力在当前周期明确不做，以保持代码简洁与维护聚焦：
- 多环境配置方案切换（办公网/VPN/多现场）
- SMTP 邮件告警、复杂告警分级路由/值班排班、Syslog 转发
- 在线自动检查更新与自动下载升级器

---

## 2. 分阶段版本规划

### 阶段 1：`v3.1` — 交互拓扑、多渠道告警与资产台账

**核心目标**：在零新增第三方依赖前提下，补齐网络拓扑可视化、主流政企群机器人通知覆盖、设备资产台账以及正式的升级迁移保障。

#### 2.1 交互式网络拓扑图（纯 Tkinter Canvas）
- **构图方式**：
  - 直接复用目标已有的 `parent_id`（上游依赖）自动生成分层拓扑图，零额外配置即可出图。
  - 支持鼠标拖拽节点微调坐标并持久化保存（如存入 `config/topology_layout.json` 或 `settings`），支持画布缩放、平移、一键自动重排。
  - 节点与连线实时联动状态染色（在线/慢响应/离线/受上游影响高亮），双击节点直达统一「设备详情中心」。
- **LLDP 邻居辅助发现**：
  - 通过 SNMP 读取 `lldpRemTable`（`1.0.8802.1.1.2.1.4.1.1`）与本地端口描述，识别已纳管交换机间的物理互联关系。
  - 提供「扫描 LLDP 建议连线」交互窗，用户勾选确认后自动写入 `parent_id` 与上联口备注（不强制覆盖手工配置）。

#### 2.2 多渠道 Webhook 告警扩展
- 抽离统一告警通知适配层（兼容现有 `app/integrations/wechat.py`），新增：
  - **钉钉机器人**：支持 Webhook + 可选 HMAC-SHA256 加签（Secret 自动脱敏）。
  - **飞书机器人**：支持 Webhook + 可选签名校验（Secret 自动脱敏）。
  - **通用自定义 JSON Webhook**：支持自定义 Header / JSON 模板变量（如 `{{title}}`、`{{content}}`、`{{level}}`、`{{target}}`），便于对接政企内网自建告警平台。
- 每个渠道支持独立启用开关、脱敏存储与「发送测试消息」。

#### 2.3 资产台账与平滑升级迁移机制
- **资产台账扩展**：
  - 为监控目标新增可选资产字段：`asset_tag`（资产编号）、`location`（机房/机柜/U 位）、`owner`（负责人/联系方式）、`warranty_until`（维保到期日 `YYYY-MM-DD`）。
  - 支持维保临期提醒（可配置提前天数，汇总到工作台提示与每日巡检报告）以及一键导出 **CSV（UTF-8 BOM，Excel 直接打开不乱码）** 资产台账。
- **平滑升级迁移机制**：
  - 在配置加载与 SQLite 初始化阶段引入版本检查与升级前自动备份，保证从 `v2.x` / `v3.0.0` 平滑升级到 `v3.1+`。

---

### 阶段 2：`v3.2` — 国产信创深度采集与网络排障利器

**核心目标**：深化政企内网国产设备的 SNMP 覆盖深度，将告警从“通不通/CPU高不高”推进到“物理链路、硬件健康与终端精准定位”。

#### 2.4 国产/信创厂商 OID 扩展 + 自定义 OID 模板
- 扩展内置厂商 OID 库（`app/core/snmp_profiles.py`）：
  - **国产安全/防火墙**：深信服（Sangfor）、奇安信/网神、启明星辰、天融信、山石网科、迪普。
  - **国产数通与服务器 BMC**：中兴（ZTE）、迈普（Maipu）、锐捷补充型号、浪潮/曙光/华为 iBMC。
- **自定义 OID 模板机制**：
  - 支持通过 `config/custom_oid_profiles.json` 定义企业 OID 前缀、匹配关键字与指标 OID（CPU/内存/温度/风扇/电源/光功率）。
  - 提供可视化「自定义 OID 模板」编辑与在线探测测试窗，遇到小众设备免改代码自行适配。

#### 2.5 硬件健康与链路质量深度采集
- **交换机端口错包/丢包监控**：
  - 采集 `ifInErrors` / `ifOutErrors` / `ifInDiscards` / `ifOutDiscards` 的相邻周期增量速率，支持配置异常阈值告警并在端口列表中高亮标记（提前发现网线老化、双工不匹配与光模块劣化）。
- **风扇 / 电源硬件状态**：
  - 针对华为/华三/思科/锐捷及国产扩展厂商补齐风扇与电源状态 OID，异常时触发硬件故障告警。
- **光模块 DDM 光功率监测**：
  - 支持主流厂商私有 DDM OID 采集收/发光功率（dBm），对不支持 DDM 的老设备优雅降级不报错；在端口详情中展示光衰状态并支持低光功率预警。

#### 2.6 ARP / MAC 终端定位工具
- 新增独立排障窗口「IP / MAC 终端定位」：
  - 输入目标 IP 或 MAC 地址，并发查询已纳管三层核心设备的 ARP 表（`ipNetToMediaTable`）解析 `IP ↔ MAC`。
  - 并发查询接入/汇聚交换机的 MAC 转发表（`dot1dTpFdbTable` / `dot1qTpFdbTable`）与端口映射（`dot1dBasePortIfIndex`）。
  - 自动过滤多 MAC 聚合的上联 Trunk 口（按端口学习 MAC 数阈值或 LLDP 上联标记识别），精准输出终端所在的 **接入交换机、物理接口、VLAN 与端口速率**。

---

### 阶段 3：`v4.0` — 局域网共享与交换机配置治理

**核心目标**：让单机运维成果可安全共享给局域网同事/大屏机，并补齐网络变更前后的交换机配置备份与审计闭环。

#### 2.7 内置局域网只读 Web 大屏（纯 Python 标准库）
- 基于 `http.server.ThreadingHTTPServer` 实现嵌入式轻量只读 HTTP 服务：
  - **默认关闭**；开启时可配置绑定地址、监听端口与可选访问密码/PIN（Cookie Session 鉴权）。
  - **100% 离线自包含**：前端 HTML/CSS/SVG/JS 全部内嵌，无任何外部字体或 JS CDN 请求。
  - **严格只读接口**：仅暴露只读 JSON API 与前端视图，支持浏览器/大屏机实时查看：
    - 深色 NOC 监控大屏（KPI、可用率、状态总览）
    - 交互式网络拓扑图（共享本地布局坐标）
    - 设备状态列表与设备详情摘要
    - 近期故障事件与统计摘要

#### 2.8 交换机配置定时备份与 Diff 归档
- 引入纯 Python `paramiko` SSH 客户端，内置老旧交换机 KEX / Cipher / HostKey 算法兼容配置，并确保 Windows x64 与麒麟 `amd64`/`arm64` CI 打包稳定。
- **安全凭据管理**：
  - 支持创建复用型「只读 SSH 凭据模板」并按设备绑定；凭据使用本机派生密钥加密保存，严禁明文入日志，脱敏配置包自动剔除。
- **只读采集与版本 Diff**：
  - 内置主流厂商只读拉取命令模板（华为/华三 `display current-configuration`、思科/锐捷 `show running-config` 等，自动处理分页 `screen-length 0 temporary` / `terminal length 0`）。
  - 支持手动触发与按计划定时自动备份，将配置版本归档至 `data/config_backups/`，仅在配置内容有实质变更时生成新版本快照，并提供可视化前后 Diff 对比视图。

### 阶段 4：`v4.1` — 本机 Web 工作台取代 Tkinter 界面

> 设计依据：`docs/superpowers/specs/2026-12-04-web-ui-design.md`；实施计划：`docs/superpowers/plans/2026-12-05-web-ui-implementation-plan.md`。

#### 2.9 后台守护进程 + 本机 Web 界面（默认入口）
- 程序启动即为常驻后台守护进程：监控、告警、托盘、本机管理服务（只监听 `127.0.0.1` 随机端口，一次性引导换取会话）与可选的局域网只读服务（FastAPI + uvicorn）。
- 界面在独立的 `--ui-window` 子进程中打开（Windows 使用系统 WebView2；Linux 及没有 WebView 的电脑自动改用系统浏览器 `--app=` 应用窗口），关闭窗口不影响监控；再次双击程序只会唤醒已有窗口。
- 启动参数：`--autostart` 开机静默启动到托盘；`--browser` 强制使用浏览器应用窗口；`--classic` 回退旧 Tkinter 界面（**仅保留一个发布周期**，`v4.2` 移除）。
- 前端为 Vue 3 + Vite 构建的离线单页应用（`frontend/` → `app/web_static/`），构建时校验不引用任何外部资源。

#### 2.10 打包与发布
- Windows：PyInstaller `onedir` 安装版（`build.spec`）+ 单文件便携版（`build_portable.spec`）；Inno Setup 同一脚本编译默认安装包与内含离线 WebView2 运行时的内网安装包（`/DBundleWebView2`）。
- 银河麒麟 / Linux：在 `quay.io/pypa/manylinux_2_28_{x86_64,aarch64}` 容器中用其自带 Python 3.13 构建，并以 `scripts/check_glibc_floor.py --max-glibc 2.28` 强制校验产物最高 `GLIBC_` 符号；`.deb` 声明 `Depends: libc6, iputils-ping` 与 `Recommends: pulseaudio-utils | alsa-utils`。glibc 下限 2.28 待麒麟 V10 实机 `ldd --version` 基线确认。
- `scripts/run_all_checks.py` 新增前端检查（类型检查 + Vitest + 构建）、守护进程冒烟（`--autostart`，本机服务 / 唤醒令牌 / 会话保护 / 自检目标全部正常 / SIGTERM 干净退出），可选 `--with-build`（两种打包）与 `--with-e2e`（真实窗口门禁）。

---

## 3. 版本交付检查清单（每版通用）

每个版本发布前必须满足：
1. 新增核心逻辑与 GUI 视图模型拆分为可单元测试的纯函数/模块，补齐对应 `tests/` 自动化用例且全量通过。
2. 验证从上一正式版本配置与 SQLite 数据库升级迁移不报错、不丢历史数据。
3. 验证敏感字段脱敏（日志检查 + 脱敏 ZIP 导出检查）。
4. 更新版本号（`installer/NetworkMonitor.iss`、`scripts/build_kylin.sh`、`README.md`），推送 Tag 触发 GitHub Actions 验证 Windows x64 + Kylin `amd64`/`arm64` 三端构建通过。
