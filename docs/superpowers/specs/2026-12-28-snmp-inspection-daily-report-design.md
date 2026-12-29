# 网哨 NetworkMonitor — SNMP 只读巡检与机器人日报设计文档（v2 · 评审修订稿）

- **关联需求规格书**：`NM-SNMP-PRD-01`（`NetworkMonitor-SNMP-PRD-Final.md`，首期范围 S0–S5；关键样例、角色矩阵与验收清单已完整内联于本文，实施者无需依赖外部文件）
- **代码基线**：`v4.2.0`（`6d38e8a`）
- **设计版本**：v2（已吸纳后端架构深度评审对照 `v4.2.0` 代码与脚本实测提出的全部 7 项 P0、13 项 P1 及关键 P2 修订）
- **设计日期**：2026-12-28
- **状态**：待最终审批

---

## 1. 目标、非目标与反目标

### 1.1 意图与背景
管理员在网哨本机配置一次 SNMP 巡检计划后，后台每天按设定时点主动对选定设备发起**严格只读**采集，在等待本批完成或到达汇总截止时间后生成结构化巡检报告并按渠道分段推送到指定机器人群。即使全部设备正常也能收到短报确认；事后可在本机按批次核查采集时间、每台设备的指标与失败原因以及每段消息的投递状态。

### 1.2 Goals（首期交付范围：S0–S5）
1. **S0 只读红线（发布前置）**：全链路仅调用只读 SNMP 操作（零 `SET`、无写入/自愈入口）；管理员显式确认设备只读授权，凭据/地址/模板变更自动失效；所有模板加载、保存、试读与导入入口通过允许字段白名单与 OID 子树校验；提供全仓库 AST 审查 + 隔离模拟代理（含 v1/v2c 与独立 v3 USM 响应端）零 `SET` 验收证据。
2. **S1 专项巡检计划**：支持多计划、多时点（主机本地时区）、`effective_from` 生效边界、设备范围锁定去重、汇总截止时间（默认 5 分钟）、错过/暂停恢复后补采窗口（默认 60 分钟内仅补采最近合格时点）与重启幂等认领；默认关闭，零侵入原综合日报。
3. **S2 独立批次采集**：到点主动发起新一轮只读采集；通过 `MonitorEngine` 上下文租借接口与常规轮询互斥且保障常规检测释放后立即补检；单设备设硬超时上限；截止后停止派发且不修改已发报告，严禁旧数据冒充新数据。
4. **S3 结构化日报与昨日对比**：遵循计数恒等式、角色适用矩阵与互斥主结论顺序；支持模式 A（汇总与异常明细）、模式 B（总览 + 多台合并分段详情，带最大段数上限）与全正常短报；支持昨日同计划同时点同稳定身份同比（百分点、模 `2^32` 疑似重启检测、无基线标“不可比”）；全链路 `ipaddress` 校验脱敏。
5. **S4 分渠道分段可靠投递**：复用现有四平台单槽位适配器；在 `MultiChannelNotifier` 层内置**告警优先**的共用滑动窗口限速器；默认保守判 `unknown`，仅可证明未送达才判 `failed`；仅重试可重试失败段（最多 3 次），`unknown` 禁止自动重发。
6. **S5 本机留存与工作台**：SQLite Schema v5 独立 6 表（显式事务清理，不依赖未开启的 SQLite 外键级联）；前端新增本地专属“自动巡检”工作台（巡检计划 / 执行记录 / 报告预览）与目标只读确认入口，四大操作严格解耦。

### 1.3 Non-Goals（首期明确不做，不阻塞 S0–S5）
- 第 06 节“网络抓包与分析（PCAP / 限时采集）”及“内嵌只读运维终端”。
- 同平台多机器人地址配置（首期复用 `settings.json` 每平台 1 槽位，试点后再扩展）。
- 前端独立“巡检计划导入/导出”功能（但全局配置包导入会钩挂 `readonly_guard` 校验，跨机自动失效只读确认）。
- Excel / HTML 导出、长期跨月趋势报表、服务器版、局域网只读大屏管理入口。

### 1.4 Anti-Goals（出现即判验收不通过）
- 任何代码路径、模板加载/保存/试读、配置恢复、手动巡检或补发包含 SNMP `SET`、设备配置修改或自动修复能力。
- 采集超时/失败/无支持指标时用旧数据填充或把零目标/全跳过/全失败/未测出有效指标报成“全部正常”。
- 任何日志、报文、数据库或响应体泄露 SNMP 团体字、v3 密钥、签名 Secret、JSON Header 凭据或完整 Webhook URL。
- 送达状态不明（`unknown`）或进程崩溃中断在途发送时自动重发刷屏；或长日报触发限流挤掉真实故障告警。
- 破坏现有 `daily_report.py`、HTTP 网页巡检 `inspection_runs`、`targets.json` 或常规监控轮询。

---

## 2. 架构方案对比与用户已确认决策

### 2.1 候选方案与取舍
- **方案 A（已选定）**：独立后端子域 `app/core/snmp_inspection/` + SQLite Schema v5 独立 6 表，底层复用只读引擎、稳定标识、维护判定与通知适配器；只读确认独立存表且使用本地私有密钥文件做 HMAC。
- **方案 B（已否决）**：扩展 `daily_report.py`、`inspection_runs` 并把只读确认写入 `targets.json`（强耦合且跨机导入易残留过期确认）。

### 2.2 用户已确认的 8 项关键决策
1. **总体架构**：方案 A（独立巡检引擎 + Schema v5 独立表）。
2. **SNMP 协议遍历边界**：v1 严格仅用 `GET` + `GETNEXT`；v2c/v3 允许沿用 `v4.2.0` 的 `GETBULK` 加速（失败回退 `GETNEXT`），全链路严格零 `SET`。
3. **只读授权确认存放**：独立存入 SQLite `snmp_readonly_confirmations` 表，不污染 `targets.json`。
4. **模式 B 全正常形态**：全设备有效采集且全部 `normal` 且 `send_when_all_normal=1` 时，模式 A 与模式 B 统一改发简洁的 **全正常短报**。
5. **零目标 / 全跳过 / 全失败策略**：绝不报“全部正常”且**不向机器人群推送**，仅本机执行记录与纯本机告警提示。
6. **全局暂停恢复后补采**：允许；恢复监控后若仍在 `catchup_window_minutes` 补采窗口内，补采最近一个合格时点。
7. **模式 B 分段上限与合并**：接受多台设备合并到一段，并设每批最大段数上限（默认最多 `6` 段：1 段总览 + 最多 5 段设备明细，超出部分改为“仅异常/预警明细 + 其余正常设备见本机执行记录”），优先保障真实故障告警不限流。
8. **端口错包/丢包增量口径**：坚持同一单设备租借内 **2 秒受控双采样并按实际间隔折算为每分钟速率**（`delta / elapsed_s * 60`），显式标注采样间隔秒数；带宽在 v2c/v3 下采用 64 位计数器双采样，v1 标不支持。

---

## 3. S0 只读边界与安全校验设计

### 3.1 只读协议红线与带状态遍历接口（修订 P0-2）
- 严禁在全仓库任何位置导入 `setCmd` 或构造 `SetRequestPDU`。
- 在 `app/core/snmp_check.py` 新增带状态的表遍历接口（保留原 `_walk_column` 为薄包装，不破坏常规轮询）：
  ```python
  @dataclass(frozen=True)
  class WalkResult:
      rows: list[tuple[tuple[int, ...], Any]]
      status: Literal["complete", "truncated", "timeout", "error", "no_such", "not_asked"]
      error_msg: str = ""
  ```
  - 达到 `_MAX_WALK_ROWS = 512` 必须返回 `status="truncated"`；
  - 遇到非超时协议/网络错误返回 `status="error"`；
  - 设备明确返回 `NoSuchObject`/`NoSuchInstance`/`EndOfMibView` 空表返回 `status="no_such"`（用于精确判定 `unsupported`）；
  - 因前序已静默或超预算未发起请求返回 `status="not_asked"`（用于判定 `missing`）。
- 巡检采集器 `collector.py` **只能调用**该带状态遍历接口与单点带状态 GET，严禁调用会写 `_PORT_COUNTER_CACHE` 的 `snmp_check.check()`。

### 3.2 只读授权确认与两阶段模板校验（修订 P0-3、P1-1）
- **独立本地 HMAC 密钥（修订 P1-1）**：
  - 在 `config/.snmp_ro_hmac.key` 生成 32 字节本地随机密钥（通过 `app/utils/private_files.py` 设私有权限），**严禁写入 SQLite、严禁打入配置导出包/备份包**。
  - 好处：常规 Schema 升级（如未来 v5→v6）不会因 `db_migration.py` 轮换 `database_identity` 而使全量确认静默失效；即使数据库文件被拷走或导入他机，缺少本机密钥即全部自动失效；同时抵御离线字典猜测低熵团体字。
- **凭据指纹 `credential_fingerprint`**：
  - 使用本机密钥对规范化 JSON 列表计算 `HMAC-SHA256`：
    `json.dumps([address, snmp_port, snmp_version, community, v3_user, v3_auth_proto, v3_auth_key, v3_priv_proto, v3_priv_key], ensure_ascii=False, separators=(",", ":"))`
- **两阶段自定义模板防绕过机制（修订 P0-3）**：
  - 确认时无需连设备，确认表记录当时已批准的自定义模板摘要快照 `approved_custom_profiles_json`（映射 `{ profile_id: sha256(canonical_json(enterprise_prefixes, keywords, all_sorted_oids)) }`）以及 `device_role`。
  - **界面状态校验**：若当前 `credential_fingerprint` 或 `device_role` 变更 → 立即标 `invalidated`；若现存自定义模板集中出现确认后新增或修改的模板，也提示“自定义模板有变更，需复核确认”（或显示受影响状态）。
  - **采集时两阶段执行（硬防线）**：
    1. **阶段 1**：仅 GET 标准 system 组 4 个标量（`sysDescr` / `sysObjectID` / `sysUpTime` / `sysName`），并调用 `match_vendor_profile`；
    2. **阶段 2 门禁**：若命中的是自定义模板（`profile.get("custom")` 为真），核对其 `(profile_id, 实时模板摘要)` 是否存在于该设备确认记录的 `approved_custom_profiles_json` 中；**不在则立即终止该设备采集，记为 `skipped（只读授权已失效：命中未批准自定义模板）`，绝不发送任何后续厂商 OID**。

### 3.3 全入口允许字段白名单与 OID 子树校验（修订 P0-3、P1-12）
在 `app/core/snmp_inspection/readonly_guard.py` 实现集中校验，并强制接入**全部 5 个入口**：
1. 自定义 OID 模板保存（`snmp_profiles.save_custom_profiles`）
2. 启动加载自定义 OID 模板（`assembly.py` → `snmp_profiles.load_custom_profiles`，阻止手工篡改 JSON 绕过）
3. 在线 OID 模板试读（`app/web/routers/tools_data.py` `probe_oid_profile` 入口，发包前先校验）
4. 巡检计划新建/编辑/启用（`routers/snmp_inspections.py`）
5. 全局配置包导入/恢复（`tools_data.py` 导入路由与 `upgrade_guard`）

校验规则：
- **允许字段白名单（在 `normalize_oid_profile` 之前执行）**：明确列出模板与计划请求体允许的顶层键集合，出现任何未知字段或写语义字段直接 400 拒绝（不依赖易漏的黑名单，不静默丢弃）。
- **OID 语法与子树规则**：
  - 严格匹配 `^\.?[0-9]+(\.[0-9]+){3,31}$`；
  - 允许根前缀：标准只读分支 `1.3.6.1.2.1.`、`1.0.8802.1.1.2.`；厂商私有分支 `1.3.6.1.4.1.<enterprise>.<sub1>.<sub2>...`（**`1.3.6.1.4.1.` 下至少再有 3 级子弧**，且拒绝直接将 `enterprise_prefixes` 自身作为读取 OID）；
  - 单模板总 OID 上限 `64`；单次表遍历上限 `512` 行。

### 3.4 S0 验收证据规范（修订 P1-12）
1. **全仓库 AST 白名单审查**：测试扫描整个 `app/`（含 `endpoint_locator.py`、`snmp_check.py`、`snmp_inspection/*`），断言从 `pysnmp` 导入的 PDU/命令仅限于 `{getCmd, nextCmd, bulkCmd}` 及认证/传输辅助类型，零 `setCmd` / `SetRequestPDU`。
2. **双模拟代理零 SET 实测**：
   - 扩展 `tests/_snmp_agent.py`（v1/v2c）记录全部入站 PDU 类型与 OID，收到 `SET` 或任何未知 PDU 立即使测试失败；
   - **独立建设 SNMPv3 USM 测试响应端**（覆盖 `authPriv` 加密会话），验证 v3 合法任务入站 `SET == 0`、认证失败与拒绝访问均不提权；
   - 验证越界 OID、含未知/写字段请求在发包前即被拒绝（代理入站包数严格为 `0`）。

---

## 4. SQLite Schema v5 存储设计（修订 P0-1、P0-7、P1-7、P1-8）

在 `app/utils/database.py` 将 `SCHEMA_VERSION` 从 `4` 升至 `5`。**注意**：现有数据库未开启 `PRAGMA foreign_keys=ON`（且不应全局开启以免影响旧表行为），因此以下新表**不写 `ON DELETE CASCADE`**，全部关联清理均由代码在同一写事务内按 `deliveries → reports → items → runs` 顺序显式删除并辅以孤儿清扫。

```sql
-- 1. 设备只读授权确认表
CREATE TABLE IF NOT EXISTS snmp_readonly_confirmations (
    target_ref TEXT PRIMARY KEY,              -- 优先 check_id，兼容无 check_id 时回退 target_key
    target_key TEXT NOT NULL,
    device_role TEXT NOT NULL DEFAULT 'other',
    credential_fingerprint TEXT NOT NULL,     -- 本地私有密钥 HMAC-SHA256(canonical JSON)
    approved_custom_profiles_json TEXT NOT NULL DEFAULT '{}', -- {profile_id: sha256(prefixes+keywords+oids)}
    confirmed_at TEXT NOT NULL,
    confirmed_by TEXT NOT NULL DEFAULT '本地管理员',
    note TEXT NOT NULL DEFAULT ''
);

-- 2. SNMP 专项巡检计划表
CREATE TABLE IF NOT EXISTS snmp_inspection_plans (
    plan_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    effective_from TEXT NOT NULL,             -- 启用或修改时点时刷新；早于此时点的槽位不补采不记 missed
    schedule_times_json TEXT NOT NULL,        -- ["08:00", "17:30"]
    scope_type TEXT NOT NULL,                 -- 'all' | 'groups' | 'targets'
    scope_refs_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,               -- ["identity","uptime","resources","critical_ports","hardware", ...]
    report_mode TEXT NOT NULL DEFAULT 'summary', -- 'summary' | 'detailed'
    max_segments_per_batch INTEGER NOT NULL DEFAULT 6, -- 模式 B 最大段数上限（含总览）
    channels_json TEXT NOT NULL DEFAULT '[]',
    hide_address INTEGER NOT NULL DEFAULT 1,
    send_when_all_normal INTEGER NOT NULL DEFAULT 1,
    cutoff_minutes INTEGER NOT NULL DEFAULT 5,
    catchup_enabled INTEGER NOT NULL DEFAULT 1,
    catchup_window_minutes INTEGER NOT NULL DEFAULT 60,
    retention_days INTEGER NOT NULL DEFAULT 30,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 3. 巡检执行批次表
CREATE TABLE IF NOT EXISTS snmp_inspection_runs (
    run_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    plan_name TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,               -- 'scheduled' | 'catchup' | 'manual'
    plan_date TEXT NOT NULL,                  -- YYYY-MM-DD（跨午夜仍归属原计划日）
    slot_time TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT,
    started_at TEXT NOT NULL,
    cutoff_at TEXT NOT NULL,
    finished_at TEXT,
    purge_after TEXT NOT NULL,                -- 创建时按 retention_days 算好（删除计划后仍按此留存清理）
    crash_retry_count INTEGER NOT NULL DEFAULT 0, -- 同槽位崩溃重跑计数（上限 1，防崩溃循环）
    collection_status TEXT NOT NULL,          -- 'running'|'completed'|'partial'|'missed'|'skipped_paused'|'failed'|'aborted_crash'
    delivery_status TEXT NOT NULL DEFAULT 'not_sent', -- 'not_sent'|'suppressed_empty'|'suppressed_normal'|'pending'|'sent'|'partial'|'failed'|'unknown'
    skip_reason TEXT NOT NULL DEFAULT '',
    report_mode TEXT NOT NULL,
    hide_address INTEGER NOT NULL DEFAULT 1,
    send_on_complete INTEGER NOT NULL DEFAULT 1,
    summary_counts_json TEXT NOT NULL DEFAULT '{}',
    config_snapshot_json TEXT NOT NULL DEFAULT '{}'
);
-- 幂等认领唯一索引：排除 aborted_crash 与 skipped_paused（允许崩溃重跑上限 1 次 & 暂停恢复后窗口内补采）
-- 代码必须用 INSERT + 捕获 IntegrityError（严禁 INSERT OR IGNORE 以免吞掉 NOT NULL 错误）
CREATE UNIQUE INDEX IF NOT EXISTS uq_snmp_runs_claim
    ON snmp_inspection_runs(plan_id, plan_date, slot_time)
    WHERE trigger_kind IN ('scheduled', 'catchup')
      AND slot_time <> ''
      AND collection_status NOT IN ('aborted_crash', 'skipped_paused');
CREATE INDEX IF NOT EXISTS idx_snmp_runs_plan_time
    ON snmp_inspection_runs(plan_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_snmp_runs_purge
    ON snmp_inspection_runs(purge_after);

-- 4. 批次逐台设备采集结果表
CREATE TABLE IF NOT EXISTS snmp_inspection_items (
    run_id TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    asset_id TEXT NOT NULL DEFAULT '',
    target_key TEXT NOT NULL,
    target_name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    target_group TEXT NOT NULL DEFAULT '默认',
    target_addr TEXT NOT NULL,
    device_role TEXT NOT NULL DEFAULT 'other',
    collection_status TEXT NOT NULL,          -- 'valid' | 'failed' | 'cutoff_incomplete' | 'skipped'
    conclusion TEXT NOT NULL DEFAULT '',      -- 'abnormal' | 'warning' | 'data_incomplete' | 'normal'
    tags_json TEXT NOT NULL DEFAULT '[]',
    in_maintenance INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    latency_ms REAL,
    uptime_ticks INTEGER,                     -- 原始 sysUpTime ticks（用于模 2^32 重启检测）
    error_kind TEXT NOT NULL DEFAULT '',
    error_msg TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    diff_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, target_ref)
);

-- 5. 批次脱敏报告分段表（存基础正文；人工补发时在发送层加历史补发头并预留长度预算）
CREATE TABLE IF NOT EXISTS snmp_inspection_reports (
    run_id TEXT NOT NULL,
    report_mode TEXT NOT NULL,
    channel TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    segment_total INTEGER NOT NULL,
    title TEXT NOT NULL,
    content_markdown TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, report_mode, channel, segment_index)
);

-- 6. 分渠道分段投递记录表
CREATE TABLE IF NOT EXISTS snmp_inspection_deliveries (
    delivery_id TEXT PRIMARY KEY,
    send_batch_id TEXT NOT NULL,              -- 单次自动投递或单次人工补发批号（防双击重复发送）
    run_id TEXT NOT NULL,
    is_resend INTEGER NOT NULL DEFAULT 0,
    channel TEXT NOT NULL,
    webhook_hash TEXT NOT NULL DEFAULT '',    -- 投递目标地址摘要（重试前校验地址未变更）
    report_mode TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    segment_total INTEGER NOT NULL,
    status TEXT NOT NULL,                     -- 'pending' | 'sending' | 'sent' | 'failed' | 'unknown'
    retryable INTEGER NOT NULL DEFAULT 1,     -- 永久失败（如鉴权/签名错）为 0，不再重试
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,                 -- 过期截止时间（如补采窗结束）；超期自动转 failed: 已过期
    next_retry_at TEXT,
    sent_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_snmp_deliveries_seg
    ON snmp_inspection_deliveries(send_batch_id, channel, segment_index);
CREATE INDEX IF NOT EXISTS idx_snmp_deliveries_run
    ON snmp_inspection_deliveries(run_id, channel, segment_index);
CREATE INDEX IF NOT EXISTS idx_snmp_deliveries_retry
    ON snmp_inspection_deliveries(status, next_retry_at);
```

- **清理、锁与备份联动（修订 P0-1、P1-8、P1-9、P2-3）**：
  - 高频写库统一走 `database._write_turn()`；
  - `database.py` 暴露 `cleanup_snmp_inspections(now_iso, batch_limit, stop)`：分批查询 `purge_after < now_iso` 且 `collection_status <> 'running'` 且无 `pending/sending` 投递的 `run_id`，在同一事务内按 `deliveries → reports → items → runs` 删除，并清扫孤儿行；`history_cleanup.py` 调度调用该接口；
  - 回退导出时，`rollback_export._TABLES` 仅选取 5 张巡检表的运维列，按列白名单比对备份并导出新增或有变化的记录。涉及的表为 `snmp_inspection_plans`、`snmp_inspection_runs`、`snmp_inspection_items`、`snmp_inspection_deliveries` 和 `snmp_readonly_confirmations`。
  - 不导出 `snmp_inspection_reports` 表及其消息正文，也不导出快照 JSON、备注、Webhook 摘要、`credential_fingerprint` 和 `approved_custom_profiles_json`。
  - 写入巡检 CSV 前，对所有字符串脱敏。含 `://` 的 URL 所在单元格整格替换为 `[地址已隐藏]`，其余文本隐藏裸 IPv4、IPv6、查询参数中的敏感令牌、Bearer 令牌和明文密码等凭据，保留正常的编号、时间戳、状态和版本号。

---

## 5. 核心后端引擎设计（`app/core/snmp_inspection/`）

### 5.1 与常规轮询的设备租借与并发安全（修订 P0-4、P1-3、P1-10、P2-11）
- 在 `MonitorEngine` 新增上下文管理器 `lease_target(target, timeout_s)`（在 `finally` 中保证释放）：
  - 独立维护 `_leased: set[str]`（按 `target_key`）与 `_leased_endpoints: set[tuple[str, int]]`（按 `(address, snmp_port)` 防止多目标同地址端口双采）以及 `_regular_waiting: set[str]`；
  - 常规轮询（`_reserve_targets`）或手动 `check_now` 遇到 `_leased` 时，将该 key 记入 `_recheck` 与 `_regular_waiting`；
  - 租借释放时，自动唤醒调度循环立即执行 `_recheck` 中的常规检测，杜绝漏周期和过期误报；
  - 只要某 key 在 `_regular_waiting` 中，巡检不得抢先再次租借；
  - **锁顺序硬约束**：`lease_target` 仅短暂持有 `monitor._lock` 操作内存集合，**持锁期间绝不调用 `runtime` 或 `database`**（满足已有 `runtime._lock → monitor._lock` 顺序，零死锁路径）。
- **单设备硬超时 & 运行中暂停/休眠/配置变更感知**：
  - 巡检独立线程池 `ThreadPoolExecutor(max_workers=6)`，单设备全程包裹 `asyncio.wait_for(..., timeout=min(45.0, remaining_cutoff_s))`（彻底封堵 `_get_one` / `_fetch_disks` 长阻塞）；
  - 采集前向 `ResultGate` 领票，写结果前验证票据有效（若中途发生全局暂停、系统休眠或目标配置被改，票据失效并记为 `cutoff_incomplete` / `skipped`）；
  - 休眠唤醒后同步遵守 `20s` 网卡就绪宽限再触发补采；运行时截止判断使用 `time.monotonic()`，落库保留墙钟 `cutoff_at`。
- **退出生命周期（修订 P1-10）**：由 `MonitorRuntime` 统一管理巡检调度器与投递器启停，`runtime.shutdown()` 按顺序先停巡检调度/投递并取消在途等待，再停 `MonitorEngine`，最后关闭数据库。

### 5.2 采集细节：关键口、64 位带宽、2 秒错丢包双采样与角色矩阵（修订 P0-2、P1-4、P1-5、P1-6、P2-4..6）
1. **关键端口精确采集**：先通过 `WalkResult` 遍历 `ifDescr`，对每个配置的关键口名要求**唯一匹配**（修订 P2-5，如 `1/0/2` 不得模糊匹配到 `1/0/20`；歧义匹配标配置待核实）；找到索引后**直接 GET 对应 `ifOperStatus.<idx>`**（不依赖全表 `ifOperStatus`）；
   - `ifDescr` 遍历 `status == "complete"` 但找不到端口 → `MISSING`（归 `data_incomplete` / 配置待核实，**不判 Down**）；
   - `ifDescr` 遍历 `truncated/timeout/error` → 未找到项为 `UNREAD`（归 `warning` + `missing_metrics`）；
   - 明确读到 `ifOperStatus != 1` → `abnormal`。
2. **2 秒双采样（带宽 + 错包/丢包）**：
   - 带宽在 v2c/v3 下采 64 位 `ifHCInOctets` (`1.3.6.1.2.1.31.1.1.1.6`) 与 `ifHCOutOctets` (`1.3.6.1.2.1.31.1.1.1.10`)，v1 直接标 `unsupported`；
   - 错包/丢包采 `ifInErrors`/`ifOutErrors`/`ifInDiscards`/`ifOutDiscards`，同一租借周期内间隔 `2.0s` 采样两次，并将 `sleep(2.0)` 显式顺延出 30s 表遍历 I/O 预算（仍受 45s 单设备硬上限约束）；
   - 两次遍历均 `status == "complete"` 且 `v2 >= v1` 时计算速率（带宽 Mbps；错丢包折算为 `delta / elapsed_s * 60` 条/分钟并与 `snmp_port_error_threshold` 对比，报告显式标注采样间隔秒数）；**不使用** `_counter32_delta` 自动加 `2^32`，遇到计数器回绕/复位或任一次不完整一律标 `missing`/`incomparable`，严禁补零。
3. **光功率阈值**：按 `settings.snmp_ddm_low_rx_dbm` 对采集到的全部 DDM 通道实时重算低光功率端口列表（不复用写死的 `-20 dBm`）。
4. **v2c vs v3 报错区分**：v2c 超时错误文案为 `超时（也可能是团体字错误）`；v3 USM 认证/加密失败归为 `auth_failed`。
5. **角色 × 指标组适用矩阵（修订 P1-6）**：

| 设备角色 | 默认适用指标组 | 不适用项（标 `unsupported`） |
| :--- | :--- | :--- |
| `switch` | `identity`, `uptime`, `critical_ports`, `bandwidth`*(v2c/v3)*, `port_quality`, `resources`*(CPU/内存，匹配厂商模板)*, `temperature`*(匹配模板)*, `hardware`*(匹配模板)*, `optical_ddm`*(匹配模板)* | `disk` |
| `server` | `identity`, `uptime`, `resources`*(CPU/内存/磁盘)*, `hardware`*(匹配 BMC/自定义模板)*, `temperature`*(匹配模板)* | `critical_ports`, `optical_ddm` |
| `other` | `identity`, `uptime`；若命中自定义/厂商模板则开放模板覆盖项 | 未覆盖指标一律标 `unsupported` |

   - **硬规则**：除 `identity`/`uptime` 外，若本计划勾选的业务指标组在该设备上**一项有效测量值都未取得**（例如 `other` 角色全为 `unsupported`），主结论不得判 `normal`，必须归为 `data_incomplete`（并在备注说明“无适用巡检指标，请核对设备角色或模板”）。

### 5.3 判定规则、疑似重启公式、全链路脱敏与报告模板（修订 P1-5、P1-11）
1. **计数恒等式**：`planned == valid + failed + cutoff_incomplete + skipped`；`valid == abnormal + warning + data_incomplete + normal`。硬件更换（`targets.py`）同步刷新 `targets` 范围计划的 `target_ref`；执行时找不到的引用记为 `skipped（目标不存在）`（修订 P1-13）。
2. **疑似重启精确判定（修订 P1-5）**：
   - 保存原始 `uptime_ticks`；对比昨日同计划同时点同 `target_ref` 有效记录：
     `expected = (prev_ticks + int(elapsed_seconds * 100)) % (2 ** 32)`
   - 计算环上落差 `lag = (expected - curr_ticks) % (2 ** 32)`：若 `lag > 300 * 100`（超 5 分钟容差）且未接近 `2^32`（即非时钟轻微偏快），标记 `suspected_reboot`（文案保持“疑似重启”）。此公式既捕获“昨日运行 1h → 重启 → 今日运行 23h”，又自然跨越 497 天 32-bit 回绕。
3. **全链路脱敏（修订 P1-11）**：
   - `hide_address=1` 时，对 `target_name`、`sys_name`、`plan_name`、`target_group`、`port_name`、`error_msg` 中疑似 IP 片段先匹配再经 `ipaddress.ip_address()` 校验后替换为 `[地址已隐藏]`（避免误伤软件版本号与时间）；
   - `sys_descr` 仅在解析出可靠型号/版本后展示型号与版本，不原样透出原始 `sys_descr`；
   - 修复 `notifiers.py._secret_values()` 改用 `parse_custom_headers` 提取 JSON 格式自定义 Header 值。
4. **内联报告模板规范（对齐 PRD 第 03 节）**：
   - **模式 A（汇总与异常明细）**：标题行（`网哨 · {计划名} ｜ {范围名} ｜ {开始HH:MM}–{完成HH:MM}`）→ 计数行 + 地址隐藏声明 → `优先处理`（异常明细与昨日对比）→ `资源预警`（阈值与百分点差）→ `待核实`（失败/未完成/数据不全/跳过原因，零旧数据）→ 其余正常一句汇总。
   - **模式 B（先发总览，再发多台合并分段详情）**：第 1 段为总览；第 2..N 段标题 `网哨 · {范围名} ｜ {时点} 批次 ｜ 设备明细 {k}/{m}`，将多台设备紧凑合并以充分利用单段预算且受 `max_segments_per_batch`（默认 6 段）硬上限约束；超出上限时仅保留异常/预警/失败明细，末尾附“其余 X 台正常设备请在本机执行记录查看”。
   - **全正常短报**：`{范围名}{计划名}完成，{planned} 台全部采集成功，未发现已配置项目异常，关键口无新增中断。采集时间 {开始HH:MM}–{完成HH:MM}。`
   - **历史补发前缀（修订 P1-7）**：基础分段存于 `snmp_inspection_reports`，人工补发发送时动态在段首拼接 `【历史补发 · 原采集于 YYYY-MM-DD HH:MM】\n`，并在分段渲染时统一预留 `80` 字节前缀余量。

### 5.4 调度、崩溃恢复与局部告警隔离（修订 P0-7、P1-2、P1-7）
- **原子落盘 + 兜底扫描**：批次采集结束时，将 `runs` 终态、`items`、`reports` 与初始 `deliveries(pending)` 在**同一个数据库写事务**中提交；启动恢复同时扫描“已 `completed` 且 `delivery_status='pending'` 但 `deliveries` 为 0 行”的异常批次补建投递行。
- **崩溃重跑上限**：启动扫描遗留 `running` 批次，若零投递且在补采窗口内且该槽位 `crash_retry_count < 1`，标记 `aborted_crash` 后允许重跑 **1 次**（新行 `crash_retry_count = 1`）；达到上限仍崩溃则记 `failed` 并本机告警，杜绝崩溃死循环。
- **投递过期与崩溃态**：
  - 发起 HTTP 前必须经 `_write_turn()` 先落盘 `status='sending'`（未成功落盘绝不发 HTTP）；若 HTTP 实际返回 `sent` 但写回数据库失败，在进程内存中记录已送达 `delivery_id` 防止同进程重试（修订 P1-9）；
  - 重启发现滞留 `sending` 一律保守转为 `unknown`；发现超过 `expires_at` 的 `pending`/`failed` 一律转为 `failed（已过期，请按需手动补发）`。
- **纯本机告警隔离（修订 P1-2）**：零目标/全跳过/全失败/崩溃上限等仅本机告警事件使用 `snmp_inspection:` 前缀写入 `platform_events` 并在 `app/core/alert.py` 启动接管逻辑中显式排除（仅推送本机 UI 通知 `runtime._show_platform_message`，绝不推机器人群）。

### 5.5 异常分类与共用限速器（修订 P0-5、P0-6、P2-7、P2-8）
- **实测驱动的 `send_markdown_detailed` 分类规则（默认 `unknown`，仅可证未送达才判 `failed`）**：
  - 所有请求强制设置 `allow_redirects=False`；
  - `sent`：企微/钉钉/飞书为 HTTP 2xx 且响应为 JSON dict 且业务码字段存在并等于 `0`（不把缺失 `errcode` 当 0，防御 JSON 数组）；自定义 Webhook 为 HTTP 2xx。
  - `failed(retryable=True)`：`ConnectTimeout`、`ConnectionError` 且内层异常链含 `NewConnectionError` / `NameResolutionError` / `ConnectTimeoutError`、发送前 TLS 握手错误、HTTP `429`、平台明确限流业务码（如企微 `45009`、钉钉 `130101`、飞书 `11232`）。
  - `failed(retryable=False)`：HTTP `3xx`、非 429 的 `4xx`、平台明确返回的鉴权/签名/关键词非 0 业务码、本地配置错误（不重试，直接终态失败）。
  - `unknown`：其余所有 `ConnectionError`（含 `ProtocolError`/`RemoteDisconnected`）、`ReadTimeout`、`ChunkedEncodingError`、全部 `5xx`（除非带平台明确拒绝业务码）、2xx 非预期响应或缺少业务码、以及任何未预料异常。
- **告警优先的共用滑动窗口限速器（修订 P0-6）**：
  - 下沉至 `MultiChannelNotifier` 层，由实时告警（高优先级）与巡检日报（低优先级）共享同一渠道窗口；
  - 企微、钉钉巡检日报限速 **≤ 10 条/分钟**（预留至少一半额度给真实故障告警）；飞书 ≤ 30 条/分钟且 ≤ 2 条/秒；触发限流后**暂停整个渠道**至 `retry_after` 或平台退避截止（如钉钉限流退避），不单段重试；实施前核对三家最新官方限额文档。
- **渠道映射、健康联动与地址变更保护（修订 P2-7、P2-8）**：
  - 统一渠道映射 `{"wechat": "企业微信", "dingtalk": "钉钉", "feishu": "飞书", "custom": "自定义Webhook"}`，巡检投递结果同步写入 `notification_log`（健康页可见）；
  - 投递行保存当前 `webhook_hash`，自动重试或补发前若发现设置中的 Webhook 地址已更换，暂停自动发送并提示人工确认目标群。
- **防双击重复补发（修订 P1-7）**：每次自动投递或人工补发生成唯一 `send_batch_id`，认领发送使用原子 `UPDATE snmp_inspection_deliveries SET status='sending', attempts=attempts+1 WHERE delivery_id=? AND status IN ('pending','failed')` 并断言 `rowcount == 1`。

---

## 6. HTTP API 契约（`/api/local/snmp-inspections/*`）

全部路由挂载于 `app/web/local_app.py` 的 `/api/local` 鉴权路由组（`Depends(auth.verify_request)`），**静态路径必须先于 `{plan_id}` 参数路由注册**，严禁挂载到 `readonly_app.py`：

| 方法与路径 | 用途 | 关键约束 |
| :--- | :--- | :--- |
| `GET /api/local/snmp-inspections/readonly-status` | 列出所有 SNMP 目标只读状态 | 返回 `target_ref`, `name`, `group`, `device_role`, `snmp_version`, `status(confirmed/unconfirmed/invalidated)`, `reason`, `confirmed_at`, `note` |
| `POST /api/local/snmp-inspections/readonly-confirm` | 单台/批量确认只读授权 | Body: `{ target_refs: string[], note?: string }` |
| `POST /api/local/snmp-inspections/readonly-revoke` | 撤销只读授权（修订 P2-1，避免 URL 含 `/`） | Body: `{ target_refs: string[] }` |
| `GET /api/local/snmp-inspections/plans/template/morning` | 获取“每天早班巡检”默认模板 | 须注册在 `{plan_id}` 之前 |
| `POST /api/local/snmp-inspections/plans/check-conflict` | 检查与旧综合日报冲突 & 估算批次容量 | 返回冲突提示 + 预计采集耗时/是否超 6 并发×截止预算警告（修订 P2-10） |
| `GET /api/local/snmp-inspections/plans` | 获取巡检计划列表 | 附带 `next_run_at`, `latest_cutoff_at`, `eligible_target_count`, `unconfirmed_target_count`, `channel_readiness` |
| `POST /api/local/snmp-inspections/plans` | 新建计划 | 允许字段白名单校验；启用强校验三前提 |
| `PUT /api/local/snmp-inspections/plans/{plan_id}` | 编辑计划 | 修改时点/启用时刷新 `effective_from` |
| `POST /api/local/snmp-inspections/plans/{plan_id}/toggle` | 启停计划 | 启用时校验三前提并刷新 `effective_from` |
| `DELETE /api/local/snmp-inspections/plans/{plan_id}` | 删除计划 | 保留留存期内历史批次 |
| `POST /api/local/snmp-inspections/plans/{plan_id}/run-now` | **操作 1：立即巡检** | 默认 `send_after=false`（仅采不发，不占定时槽位） |
| `POST /api/local/snmp-inspections/plans/{plan_id}/preview` | **操作 2：预览报告** | 严格零机器人网络请求、零设备访问 |
| `POST /api/local/snmp-inspections/channels/test-push` | **操作 3：测试推送** | 显式“【模拟测试】”消息，零设备访问 |
| `POST /api/local/snmp-inspections/runs/{run_id}/resend` | **操作 4：补发历史报告** | Body: `{ channels?, failed_only?, include_unknown?, confirm_webhook_change? }`；零设备访问，带原采集时间 |
| `GET /api/local/snmp-inspections/runs` | 分页查询执行记录 | 支持 `plan_id`, `date_from`, `date_to`, `collection_status`, `delivery_status`, `limit`, `offset` |
| `GET /api/local/snmp-inspections/runs/{run_id}` | 查看单批次详情 | 返回双状态、计数摘要、逐台结果、脱敏分段与每段投递日志 |

- **SSE 事件**：复用 `/api/local/events`，广播 `snmp_inspection_run_updated` 与 `snmp_inspection_delivery_updated`（无凭据）。

---

## 7. 前端“自动巡检”工作台设计（`frontend/src/`）

- 侧边栏仅在 `!readonly` 下新增 **“自动巡检”**（`/inspections`，`localOnly: true`）。
- 三分区：`InspectionsView.vue` 内含 **巡检计划**（含早班模板、时间含义显式说明条、旧日报冲突提示、容量估算提示、四大分离操作）、**执行记录**（双状态筛选、采集+投递双摘要、批次详情抽屉含仅补发失败段与 `unknown`/Webhook 变更二次确认）、**报告预览**（模式 A/B/全正常切换 + 地址隐藏同步 + 常驻零投递提示）。
- `TargetsView` / `TargetEditSheet` 联动展示只读确认状态徽章与单台/批量确认弹窗。

---

## 8. 内联首期验收矩阵（S0–S5）

| 阶段 | 必测场景与硬断言 |
| :--- | :--- |
| **S0 只读约束** | 1. 全 `app/` AST 白名单审查零 `setCmd`/`SetRequestPDU`；<br>2. v1/v2c 代理 + 独立 v3 USM 代理记录入站 PDU：非法/越界/含未知字段任务发包前拒绝（0 包），合法任务 `SET == 0`；<br>3. 撤销确认、修改凭据/角色/新增或修改命中的自定义模板后两阶段门禁拦截跳过；全不合格禁启计划；<br>4. 全链路脱敏（含计划名/分组/端口/sysDescr/JSON Header Secret）。 |
| **S1 计划调度** | 1. 同日 `08:00`/`17:30` 多时点独立执行；10:00 新建 08:00 计划因 `effective_from` 不误补采；<br>2. 重启幂等不重发；崩溃遗留零投递 `running` 最多重跑 1 次；超窗记 `missed`；<br>3. 暂停记 `skipped_paused`，恢复后窗口内允许补采一次；跨午夜归属原计划日；休眠唤醒等 20s 宽限；旧日报不受影响。 |
| **S2 独立采集** | 1. 昨日正常 + 本轮超时，绝不引用昨日正常值；<br>2. 600 口交换机截断（512 行）不误报关键口 Down；`1/0/2` 不误匹配 `1/0/20`；`other` 无指标判 `data_incomplete`；<br>3. 设备租借释放后常规监控与 `check_now` 立即补检；单设备 45s 硬超时生效；同地址端口互斥；<br>4. 2 秒双采样 64 位带宽与错丢包折算每分钟速率，不污染 `_PORT_COUNTER_CACHE`。 |
| **S3 报告与对比** | 1. 4 台组合样例同时生成模式 A/B，计数恒等且一致；模式 B 触发最大段数上限优雅降级；<br>2. 全正常场景（模式 A/B 均统一）发全正常短报；零目标/全跳过/全失败不推群仅本机告警；<br>3. 昨日运行 1h→重启→今日 23h 与 497 天回绕均准确判定疑似重启；百分比差用“百分点”。 |
| **S4 分段推送** | 1. 渠道 A 成功 + 渠道 B 第 2 段失败 → 仅重试 B 第 2 段（最多 3 次），永久 4xx 不重试；<br>2. `ConnectionError(ProtocolError)` / `ReadTimeout` / 5xx / 崩溃遗留 `sending` 均归 `unknown` 禁止自动重发；`allow_redirects=False` 拦 3xx；<br>3. 共用限速器保障告警优先不挤掉故障告警；过期投递转 `failed: 已过期`；Webhook 变更拦自动重试；<br>4. 预览零网络请求，测试推送/补发零设备访问。 |
| **S5 历史与清理** | 1. 删除计划保留历史并按 `purge_after` 显式事务清理（无孤儿行）；<br>2. `v4→v5` 无损升级、配置包导入过 `readonly_guard`、跨机缺私有密钥自动失效确认。 |

---

## 9. 落地顺序与四方分工（按评审建议顺序锁契约后并行）

1. **阶段 0（契约与底层锁死，后端负责方 主导）**：Schema v5 表与显式事务清理 → `WalkResult` 带状态遍历 + v3 USM 模拟代理 → `MonitorEngine.lease_target` → `notifiers.py` 详细分类与共用限速器 → 后端 API 骨架就绪。
2. **阶段 1（前后端并行）**：后端负责方 完成调度/崩溃恢复/报告/投递（分支 `feat/snmp-inspection-backend`）；前端负责方 按锁定 API 契约同步开发前端“自动巡检”工作台与只读确认 UI（分支 `feat/snmp-inspection-frontend`）。
3. **阶段 2（平台集成与 S0–S5 全量验收）**：平台集成负责方 负责 `history_cleanup.py` / `db_migration.py` / `upgrade_guard.py` / `rollback_export.py` 联动与 Windows 回归（分支 `feat/snmp-inspection-platform`）；测试复核负责方 负责全仓库 AST 审查、v1/v2c/v3 零 SET 代理实测、S1–S5 异常矩阵回归测试与代码复核（分支 `feat/snmp-inspection-qa`）。
4. **共享文件唯一所有权**：`database.py`、`monitor.py`、`assembly.py`、`runtime.py`、`alert.py`、`notifiers.py`、`snmp_check.py`、`snmp_profiles.py`、`local_app.py`、`tools_data.py` 第一阶段均由后端负责方 唯一负责；`frontend/` 由前端负责方唯一负责；`history_cleanup.py`、`rollback_export.py` 等集成联动交接给平台集成负责方。
