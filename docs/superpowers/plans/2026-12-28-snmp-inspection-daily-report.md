# SNMP 只读巡检与机器人日报 Implementation Plan

> **For agentic workers:** 本项目按模块所有权与功能分支推进（后端核心 + 前端工作台 + 平台集成 + 安全与边界测试复核），各阶段在独立功能分支开发、验证并交接。任务内步骤采用 TDD 复选框（`- [ ]`）跟踪。

**Goal:** 在 `v4.2.0` 基线上完整交付 `NM-SNMP-PRD-01` 首期（S0–S5）：严格只读 SNMP 独立批次巡检、结构化日报与昨日对比、告警优先的分渠道分段可靠投递、SQLite Schema v5 留存与清理，以及本地桌面端“自动巡检”工作台。

**Architecture:** 后端新增独立子域 `app/core/snmp_inspection/` 与 SQLite Schema v5 独立 6 表（显式事务清理，不依赖未开启的外键级联），通过 `MonitorEngine.lease_target` 互斥租借、`WalkResult` 带状态遍历与 `MultiChannelNotifier` 告警优先限速器复用现有底座，零侵入既有综合日报与 HTTP 网页巡检；前端在本地桌面工作台新增 `/inspections` 三分区页面并与目标只读确认状态联动。

**Architecture Diagram:**

```mermaid
graph TD
    subgraph "Frontend Local Workbench"
        UI[InspectionsView / Plan / Runs / Preview]
        TUI[TargetsView / ReadonlyConfirmDialog]
    end

    subgraph "Local FastAPI (/api/local/snmp-inspections/*)"
        API[routers/snmp_inspections.py]
        SVC[snmp_inspection/service.py]
    end

    subgraph "SNMP Inspection Core"
        GUARD[readonly_guard.py<br/>HMAC私钥 + 白名单 + OID校验]
        SCHED[scheduler.py<br/>15s调度 + 崩溃恢复 + 补采]
        COLL[collector.py<br/>两阶段门禁 + 2s双采样 + 45s硬超时]
        RPT[report_builder.py<br/>模式A/B/短报 + 模2^32重启 + 脱敏]
        DISP[dispatcher.py<br/>sending->unknown + 过期/重试]
    end

    subgraph "Existing Core Reuse & Extensions"
        SNMP[snmp_check.py<br/>WalkResult]
        MON[monitor.py<br/>lease_target + ResultGate]
        NOTIF[notifiers.py<br/>send_markdown_detailed + 共用限速器]
        DB[(SQLite Schema v5<br/>6张独立表 + 显式事务清理)]
        CLEAN[history_cleanup.py / rollback_export.py]
    end

    UI --> API
    TUI --> API
    API --> SVC
    SVC --> GUARD
    SVC --> SCHED
    SVC --> RPT
    SVC --> DISP
    SCHED --> COLL
    SCHED --> RPT
    SCHED --> DISP
    COLL --> GUARD
    COLL --> SNMP
    COLL --> MON
    DISP --> NOTIF
    SVC --> DB
    SCHED --> DB
    DISP --> DB
    CLEAN --> DB
```

**Tech Stack:** Python 3.10+, FastAPI, SQLite3 (WAL), `pysnmp`, `requests`, `pytest`; Vue 3, TypeScript, Pinia, Vue Router, `vitest`。

**Spec:** [2026-12-28-snmp-inspection-daily-report-design.md](../specs/2026-12-28-snmp-inspection-daily-report-design.md)

## Global Constraints

- **S0 只读硬红线**：全仓库 `app/` 严禁导入 `setCmd` 或构造 `SetRequestPDU`；v1 仅允许 `GET`/`GETNEXT`，v2c/v3 允许 `GETBULK`（异常回退 `GETNEXT`）；所有写入/自愈开关均不存在。
- **凭据与隐私零泄露**：严禁在日志、SQLite、接口响应、脱敏报文、备份包中暴露 SNMP 团体字、v3 密钥、Webhook 完整地址/签名或 `.snmp_ro_hmac.key`；`hide_address=1` 时所有名称/分组/端口/错误信息中的 IP 经 `ipaddress` 校验脱敏，不原样输出 `sys_descr`。
- **现有能力零回归**：不修改既有 `daily_report.py`、不改变 `inspection_runs`/`inspection_items`（HTTP 网页巡检）、不污染 `targets.json`、不全局开启 `PRAGMA foreign_keys=ON`、不向 `readonly_app.py` 挂载任何巡检管理接口。
- **纯内网离线与 Python 3.10 兼容**：所有代码兼容 Python 3.10+ 与 Windows/Linux，前端零外部 CDN 依赖；测试只用合成数据与隔离模拟代理。
- **共享文件唯一所有权**：Phase 0 & 1A 后端共享文件由后端负责方 唯一负责；`frontend/` 由前端负责方唯一负责；`history_cleanup.py` / `rollback_export.py` 与升级集成由 平台集成负责方 负责；S0–S5 验收矩阵与复核由 测试复核负责方 负责。

## Review Focus

1. **并发改配置 + 巡检进行中竞态**：管理员编辑目标团体字或修改自定义 OID 模板时，正在运行的巡检批次不得用旧凭据或未批准模板继续采集，须在阶段 2 门禁与 `ResultGate` 写前检查双重拦截（覆盖于 Task 6、Task 8）。
2. **非标准机器人响应与重定向**：自定义 Webhook 返回 HTTP `204` 空体应判 `sent`；任意渠道返回 `302` 重定向必须因 `allow_redirects=False` 判 `failed(retryable=False)`；企微/钉钉/飞书返回 JSON 数组或缺少 `errcode` 必须判 `unknown` 且不抛 `AttributeError`（覆盖于 Task 5）。
3. **本机 HMAC 私钥缺失/轮换或跨机拷库**：删除/轮换 `config/.snmp_ro_hmac.key` 或拷贝 `monitor.db` 到新目录时，只读状态查询与计划启用不得崩溃，所有历史确认须干净降级为 `invalidated`（覆盖于 Task 2、Task 11）。
4. **跨午夜 + 本地时钟调整 + 多时点交界**：`23:58` 启动、`00:02` 结束的批次 `plan_date` 必须保持原计划日；系统时钟回拨时运行时截止仍由 `time.monotonic()` 精确触发；编辑时点刷新 `effective_from` 不误触历史槽位补采（覆盖于 Task 8）。
5. **百台设备模式 B 与真实故障告警并发冲突**：模式 B 触发 6 段上限降级输出“异常明细 + 其余见本机”，且 `MultiChannelNotifier` 共用滑动窗口限速器必须保证同分钟并发的真实故障告警优先送达（覆盖于 Task 5、Task 7）。

---

## File Structure Map

| 负责人 / 分支 | 创建 / 修改文件 | 职责 |
| :--- | :--- | :--- |
| **后端负责方**<br>`feat/snmp-inspection-backend` | Modify: `app/utils/database.py` | Schema v5 6 张独立表、幂等认领/原子落盘/显式事务清理接口 |
| | Create: `app/core/snmp_inspection/__init__.py`, `readonly_guard.py` | 本地 HMAC 私钥、凭据/模板摘要、允许字段白名单、OID 子树校验、脱敏 |
| | Modify: `app/core/snmp_profiles.py`, `app/web/routers/tools_data.py` | 接入白名单与 OID 校验（保存/启动加载/在线试读/配置导入） |
| | Modify: `app/core/snmp_check.py` | 新增 `WalkResult` 带状态遍历与单点带状态 GET，保留 `_walk_column` 包装 |
| | Modify: `tests/_snmp_agent.py`; Create: `tests/_snmp_v3_agent.py` | v1/v2c PDU 审计代理 + 独立 v3 USM `authPriv` 模拟响应端 |
| | Modify: `app/core/monitor.py` | `lease_target` 上下文管理器、`_leased`/`_leased_endpoints`/`_regular_waiting` 补检 |
| | Modify: `app/integrations/notifiers.py`, `app/integrations/wechat.py` | `DeliveryOutcome`、`send_markdown_detailed`、告警优先共用限速器、JSON Header 脱敏修复 |
| | Create: `app/core/snmp_inspection/collector.py`, `report_builder.py`, `scheduler.py`, `dispatcher.py`, `service.py` | 独立采集、报告渲染与同比、调度与崩溃恢复、可靠分段投递、门面服务 |
| | Create: `app/web/routers/snmp_inspections.py`; Modify: `app/web/local_app.py`, `app/core/alert.py`, `app/core/assembly.py`, `app/core/runtime.py`, `app/web/routers/targets.py` | 全部本地 API 路由、纯本机告警前缀排除、统一启停收尾、硬件更换同步计划引用 |
| **前端负责方**<br>`feat/snmp-inspection-frontend` | Modify: `frontend/src/types/monitor.ts`, `frontend/src/router.ts`, `frontend/src/components/layout/SidebarNav.vue`, `frontend/src/views/TargetsView.vue`, `frontend/src/components/targets/TargetEditSheet.vue`, `frontend/src/stores/monitor.ts` | 类型契约、本地专属导航、目标只读确认状态徽章与 SSE 联动 |
| | Create: `frontend/src/api/snmpInspections.ts`, `frontend/src/views/InspectionsView.vue`, `frontend/src/components/inspections/ReadonlyConfirmDialog.vue`, `InspectionPlanSheet.vue`, `InspectionRunDetailSheet.vue`, `InspectionPreviewPanel.vue` | “自动巡检”三分区工作台（计划 / 执行记录 / 报告预览）与只读确认弹窗 |
| **平台集成负责方**<br>`feat/snmp-inspection-platform` | Modify: `app/utils/history_cleanup.py`, `app/utils/rollback_export.py` | 接入 `cleanup_snmp_inspections` 分批清理、回退导出排除指纹字段、v4→v5 迁移与 Windows 全检 |
| **测试复核负责方**<br>`feat/snmp-inspection-qa` | Create: `tests/test_snmp_s0_readonly_evidence.py`, `tests/test_snmp_s1_s5_acceptance_matrix.py` | 全 `app/` AST 审查、v1/v2c/v3 零 SET 证据、S1–S5 异常矩阵全覆盖与代码复核 |

---

## Phase 0：底层契约、存储与基础能力（后端负责方，`feat/snmp-inspection-backend`）

> [!IMPORTANT]
> Phase 0 锁定全部数据库 Schema v5、安全守卫、遍历状态、设备租借与通知限速契约。每项任务必须通过独立 `pytest` 验证后再推进下一项。

### Task 1: SQLite Schema v5 增量建表与显式事务清理接口

**Files:**
- Modify: [database.py](../../../app/utils/database.py#L20-L245)
- Test: `tests/test_snmp_inspection_db.py`

**Interfaces:**
- Consumes: `MonitorDatabase._connect()`, `MonitorDatabase._write_turn()`, `apply_schema(connection)`
- Produces:
  - `SCHEMA_VERSION = 5`
  - 6 张新表：`snmp_readonly_confirmations`, `snmp_inspection_plans`, `snmp_inspection_runs`, `snmp_inspection_items`, `snmp_inspection_reports`, `snmp_inspection_deliveries`
  - 索引：`uq_snmp_runs_claim`, `idx_snmp_runs_plan_time`, `idx_snmp_runs_purge`, `uq_snmp_deliveries_seg`, `idx_snmp_deliveries_run`, `idx_snmp_deliveries_retry`
  - `MonitorDatabase` 方法：
    - `upsert_readonly_confirmation(row: dict[str, Any]) -> None` / `delete_readonly_confirmations(target_refs: list[str]) -> int` / `list_readonly_confirmations() -> dict[str, dict[str, Any]]`
    - `save_snmp_plan(plan: dict[str, Any]) -> None` / `get_snmp_plan(plan_id: str) -> dict[str, Any] | None` / `list_snmp_plans() -> list[dict[str, Any]]` / `delete_snmp_plan(plan_id: str) -> bool`
    - `claim_snmp_run(run: dict[str, Any]) -> bool`（使用 `INSERT` 捕获 `sqlite3.IntegrityError`，绝不用 `INSERT OR IGNORE`）
    - `finalize_snmp_run_atomic(run_id: str, run_patch: dict[str, Any], items: list[dict[str, Any]], reports: list[dict[str, Any]], deliveries: list[dict[str, Any]]) -> None`
    - `claim_snmp_delivery(delivery_id: str, now_iso: str) -> bool`（原子 `UPDATE ... SET status='sending', attempts=attempts+1 WHERE delivery_id=? AND status IN ('pending','failed')`，检查 `rowcount == 1`）
    - `update_snmp_delivery(delivery_id: str, patch: dict[str, Any]) -> None`
    - `list_snmp_runs(filters: dict[str, Any]) -> list[dict[str, Any]]` / `get_snmp_run_detail(run_id: str) -> dict[str, Any] | None`
    - `find_previous_day_valid_items(plan_id: str, slot_time: str, prev_date: str) -> dict[str, dict[str, Any]]`
    - 模块级函数 `cleanup_snmp_inspections(connection: sqlite3.Connection, now_iso: str, *, batch_limit: int = 200, stop: Callable[[], bool] | None = None, turn: AbstractContextManager[Any] | None = None) -> int`（同时由 `MonitorDatabase.cleanup_snmp_inspections(...)` 包装，供 `history_cleanup.Cleanup` 直接传入自身 `self._connection`/`self._stop`/`self._turn` 调用）

- [ ] **Step 1: Write failing tests in `tests/test_snmp_inspection_db.py`**
  - `test_schema_v5_upgrade_from_v4_preserves_existing_rows`：先创建 v4 库并写入 `check_history`/`inspection_runs`，调用 `apply_schema` 后断言 `PRAGMA user_version == 5`、6 张新表与全部索引存在、旧数据完好且未开启全局 `PRAGMA foreign_keys`。
  - `test_claim_snmp_run_uniqueness_and_exclusion`：断言同一 `(plan_id, plan_date, slot_time)` 二次 `claim_snmp_run` 返回 `False`；将旧行改为 `aborted_crash` 或 `skipped_paused` 后允许重新认领；缺 NOT NULL 列时必须抛出 `IntegrityError`（证明未用 `INSERT OR IGNORE`）。
  - `test_finalize_atomic_and_explicit_cleanup_leaves_no_orphans`：写入过期批次 + 子行与一条孤儿 `items` 行，以及一条 `running` 过期批次和一条含 `pending` 投递的过期批次；执行 `cleanup_snmp_inspections` 后断言已结算过期批次的 `deliveries/reports/items/runs` 与孤儿行全清零，`running` 与 `pending` 批次保留，删除计划后历史批次保留。
  - `test_claim_snmp_delivery_prevents_double_send`：对同一 `delivery_id` 并发/连续调用两次 `claim_snmp_delivery`，断言仅第一次返回 `True` 且 `attempts == 1`，`uq_snmp_deliveries_seg` 拒绝重复 `(send_batch_id, channel, segment_index)`。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_inspection_db.py -v`
  - Expected: FAIL (`SCHEMA_VERSION` is 4 / methods missing).

- [ ] **Step 3: Implement Schema v5 tables & `MonitorDatabase` inspection storage methods in `app/utils/database.py`**
  - 在 `apply_schema` 中增量创建设计文档 §4 的 6 张表和全部索引（**不写 `ON DELETE CASCADE`**），将 `SCHEMA_VERSION` 升为 `5`。
  - 所有写方法均使用 `with self._write_turn():`；`cleanup_snmp_inspections` 在单个短事务内按 `deliveries → reports → items → runs` 删除，再执行 3 条孤儿清扫（`run_id NOT IN (SELECT run_id FROM snmp_inspection_runs)`）。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_snmp_inspection_db.py tests/test_v42_upgrade_resume.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/utils/database.py tests/test_snmp_inspection_db.py && git commit -m "feat(db): add SQLite Schema v5 tables and atomic cleanup for SNMP inspections"`

---

### Task 2: S0 只读守卫、本地 HMAC 私钥、白名单校验与全链路脱敏

**Files:**
- Create: `app/core/snmp_inspection/__init__.py`
- Create: `app/core/snmp_inspection/readonly_guard.py`
- Modify: [snmp_profiles.py](../../../app/core/snmp_profiles.py#L340-L445)
- Modify: [tools_data.py](../../../app/web/routers/tools_data.py#L255-L280)（及配置导入路由 L760 附近）
- Test: `tests/test_snmp_readonly_guard.py`

**Interfaces:**
- Consumes: `app.utils.private_files`（私有权限写入）, `app.core.snmp_profiles.get_custom_profiles`
- Produces (`app/core/snmp_inspection/readonly_guard.py`):
  - `load_or_create_hmac_key(config_dir: Path) -> bytes`（文件路径 `config_dir / ".snmp_ro_hmac.key"`，32 字节随机值，不存在时原子创建）
  - `compute_credential_fingerprint(target: dict[str, Any], hmac_key: bytes) -> str`
  - `compute_custom_profile_digest(profile: dict[str, Any]) -> str`（规范化 JSON 含 `enterprise_prefixes`, `keywords`, 全部排序后 OID 集合）
  - `snapshot_approved_custom_profiles(profiles: list[dict[str, Any]]) -> dict[str, str]`
  - `evaluate_readonly_status(target: dict[str, Any], confirmation: dict[str, Any] | None, *, hmac_key: bytes, current_custom_profiles: list[dict[str, Any]]) -> dict[str, Any]`（返回 `status: "confirmed"|"unconfirmed"|"invalidated"`, `reason: str`, `custom_profiles_changed: bool`）
  - `verify_matched_profile_approved(profile: dict[str, Any], confirmation: dict[str, Any]) -> tuple[bool, str]`（阶段 2 门禁：内置模板直接放行，自定义模板核对 `profile_id` 与实时摘要是否在 `approved_custom_profiles_json` 内）
  - `validate_custom_profile_raw(raw: dict[str, Any]) -> None`（归一化前严格**允许字段白名单** + OID 语法 + 子树限制 + 单模板 ≤64 OID + 拒绝裸 `enterprise_prefixes`）
  - `validate_inspection_plan_raw(raw: dict[str, Any]) -> None`（严格允许字段白名单）
  - `redact_ip_addresses(text: str) -> str`（正则候选 + `ipaddress.ip_address()` 二次校验，替换合法 IPv4/IPv6 为 `[地址已隐藏]`，不误伤版本号如 `V200R019C10` / `4.2.0.1` 若非合法目标情境或按规则校验）

- [ ] **Step 1: Write failing tests in `tests/test_snmp_readonly_guard.py`**
  - `test_hmac_key_rotation_or_missing_invalidates_confirmation`（覆盖 Review Focus #3：新建密钥生成指纹，替换密钥文件或模拟跨机新库后 `evaluate_readonly_status` 干净返回 `invalidated` 且不抛异常）。
  - `test_validate_custom_profile_rejects_unknown_fields_and_illegal_oids`：包含 `set_oids`/`action`/`script`/任意未知键直接抛 `ValueError`；含 `1.3.6.1`、`1.3.6.1.4.1.9`（少于 3 级子弧）、裸 `enterprise_prefixes`、>64 个 OID、非法字符均抛 `ValueError`；合法 `1.3.6.1.2.1.x` 与 `1.3.6.1.4.1.2011.5.25.31.1.1.1.1.5` 通过。
  - `test_load_custom_profiles_rejects_tampered_file_entry`：往 `custom_oid_profiles.json` 写入含未知字段或越界 OID 的篡改项，`load_custom_profiles` 必须丢弃该非法模板并记录警告，绝不加载。
  - `test_two_phase_custom_profile_gate_blocks_unapproved_template`：确认后新增或修改一个匹配该设备的自定义模板，`verify_matched_profile_approved` 返回 `(False, ...)`。
  - `test_redact_ip_addresses_preserves_timestamps_and_redacts_real_ips`：验证 IPv4/IPv6 脱敏且不破坏时间 `08:00:05` 或三段版本号 `v4.2.0`。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_readonly_guard.py -v`
  - Expected: FAIL (module not found).

- [ ] **Step 3: Implement `readonly_guard.py` and wire into `snmp_profiles.py` & `tools_data.py`**
  - `snmp_profiles.normalize_oid_profile` 与 `load_custom_profiles` / `save_custom_profiles` 之前调用 `validate_custom_profile_raw(raw)`；`tools_data.py` 的在线 OID 试读入口与配置包导入入口在执行前调用 `validate_custom_profile_raw` / `validate_inspection_plan_raw`。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_snmp_readonly_guard.py tests/test_snmp_check.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/core/snmp_inspection/ app/core/snmp_profiles.py app/web/routers/tools_data.py tests/test_snmp_readonly_guard.py && git commit -m "feat(snmp): add S0 readonly guard, local HMAC fingerprint and strict OID whitelist"`

---

### Task 3: 带状态 SNMP 遍历接口 `WalkResult` 与独立 v3 USM 模拟代理

**Files:**
- Modify: [snmp_check.py](../../../app/core/snmp_check.py#L305-L380)
- Modify: [_snmp_agent.py](../../../tests/_snmp_agent.py)
- Create: `tests/_snmp_v3_agent.py`
- Test: `tests/test_snmp_walk_result.py`

**Interfaces:**
- Consumes: `pysnmp.hlapi.asyncio` (`getCmd`, `nextCmd`, `bulkCmd` only)
- Produces:
  - `WalkResult(rows: list[tuple[tuple[int, ...], Any]], status: Literal["complete", "truncated", "timeout", "error", "no_such", "not_asked"], error_msg: str = "")`
  - `GetResult(value: Any, status: Literal["ok", "no_such", "timeout", "error", "not_asked"], error_msg: str = "")`
  - `walk_column_detailed(engine, auth, transport, context, base_oid, *, max_rows=_MAX_WALK_ROWS, allow_bulk=True) -> WalkResult`（v1 自动忽略 `allow_bulk`，v2c/v3 bulk 失败回退 `nextCmd`）
  - `get_one_detailed(engine, auth, transport, context, oid) -> GetResult`
  - `extend_engine_deadline(engine, extra_seconds: float) -> None`（用于 2s 双采样显式顺延单调时钟预算）
  - `tests/_snmp_agent.py` 新增 `recorded_pdus: list[tuple[str, list[str]]]` 并在收到 `SET` 或未知 PDU 时记录并抛出/返回失败标志。
  - `tests/_snmp_v3_agent.py` 提供 `MockSnmpV3Agent(user, auth_key, priv_key, oids)`，基于 `pysnmp` engine/USM responder 实现真实 v3 `authPriv` 加密会话并记录每条入站 PDU 类型。

- [ ] **Step 1: Write failing tests in `tests/test_snmp_walk_result.py`**
  - `test_walk_result_marks_truncated_at_512_rows`：模拟 600 行端口表，断言 `walk_column_detailed` 返回 `len(rows) == 512` 且 `status == "truncated"`。
  - `test_walk_result_distinguishes_no_such_timeout_error_not_asked`：分别测试空子树（`no_such`）、超时（`timeout`）、拒绝访问（`error`）、已静默后调用（`not_asked`）。
  - `test_v1_never_sends_getbulk_and_v3_agent_records_zero_set`：对 v1 断言代理记录的 PDU 仅含 `GET`/`GETNEXT`；对 `MockSnmpV3Agent`（`authPriv`）断言读取成功且入站 `SET` 数量为 0，认证密钥错误返回 `error`。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_walk_result.py -v`
  - Expected: FAIL (`WalkResult` / `MockSnmpV3Agent` missing).

- [ ] **Step 3: Implement `WalkResult`, `GetResult`, `walk_column_detailed`, `get_one_detailed`, `extend_engine_deadline` and v1/v2c/v3 mock agents**
  - 保持现有 `_walk_column` 作为 `walk_column_detailed(...).rows` 的薄包装，确保全部现有 SNMP 测试零回归。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_snmp_walk_result.py tests/test_snmp_walks.py tests/test_snmp_check.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/core/snmp_check.py tests/_snmp_agent.py tests/_snmp_v3_agent.py tests/test_snmp_walk_result.py && git commit -m "feat(snmp): add stateful WalkResult/GetResult and v3 USM mock agent"`

---

### Task 4: `MonitorEngine.lease_target` 设备租借与自动补检

**Files:**
- Modify: [monitor.py](../../../app/core/monitor.py#L140-L490)
- Test: `tests/test_monitor_lease.py`

**Interfaces:**
- Consumes: `MonitorEngine._lock`, `_inflight`, `_recheck`, `_wake_event`, `_next_run`
- Produces:
  - `MonitorEngine.lease_target(target: dict[str, Any], *, timeout_s: float = 5.0, poll_interval_s: float = 0.2) -> AbstractContextManager[bool]`
    - 成功获取返回 `True` 并在 `finally` 中必释放；超时或检测到 `_closing` 返回 `False`。
    - 独立维护 `_leased: set[str]`、`_leased_endpoints: set[tuple[str, int]]`（对 SNMP 目标按 `(address, snmp_port)` 互斥）和 `_regular_waiting: set[str]`。
    - 持 `self._lock` 期间**严禁**调用 `runtime` 或 `database`（硬约束，维持 `runtime._lock → monitor._lock` 顺序）。
  - `MonitorEngine.is_in_wake_grace() -> bool`（暴露休眠唤醒 20s 宽限期状态给巡检调度器）

- [ ] **Step 1: Write failing tests in `tests/test_monitor_lease.py`**
  - `test_regular_check_skipped_during_lease_requeues_immediately_on_release`：租借期间触发常规 `_reserve_targets` 与 `check_now`，断言均写入 `_recheck` 与 `_regular_waiting`，且租借退出后 `_next_run` 被立即重置并触发 `_wake_event`。
  - `test_inspection_cannot_reacquire_while_regular_waiting`：常规检测处于 `_regular_waiting` 时，第二次 `lease_target` 必须让路等待常规检测先完成。
  - `test_endpoint_mutex_blocks_two_targets_sharing_same_ip_port`：两个不同名称但同 `(10.0.0.1, 161)` 的 SNMP 目标不能同时租借成功。
  - `test_lease_always_releases_on_exception`：上下文内抛异常后 `_leased` 与 `_leased_endpoints` 必清空。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_monitor_lease.py -v`
  - Expected: FAIL (`lease_target` not defined).

- [ ] **Step 3: Implement `lease_target` and `_recheck` handoff in `app/core/monitor.py`**
  - 在 `_reserve_targets` 与 `check_now` 遇到目标位于 `_leased` 或其端点位于 `_leased_endpoints` 时，加入 `_recheck` 与 `_regular_waiting`；释放租借时清空 `_leased`、对命中 `_recheck` 的 key 移除 `_next_run` 并调用 `self._wake_event.set()`。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_monitor_lease.py tests/test_monitor.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/core/monitor.py tests/test_monitor_lease.py && git commit -m "feat(monitor): add lease_target mutex with immediate regular-check recovery"`

---

### Task 5: 通知详细送达分类（`send_markdown_detailed`）与告警优先共用限速器

**Files:**
- Modify: [notifiers.py](../../../app/integrations/notifiers.py)
- Modify: [wechat.py](../../../app/integrations/wechat.py)
- Test: `tests/test_notifier_detailed_and_ratelimit.py`

**Interfaces:**
- Consumes: `requests`, `urllib3.exceptions`, `parse_custom_headers`
- Produces:
  - `CHANNEL_LABELS = {"wechat": "企业微信", "dingtalk": "钉钉", "feishu": "飞书", "custom": "自定义Webhook"}`
  - `@dataclass(frozen=True) class DeliveryOutcome`: `state: Literal["sent", "failed", "unknown"]`, `retryable: bool`, `error: str = ""`, `retry_after_seconds: float | None = None`, `webhook_hash: str = ""`
  - 四个适配器及 `MultiChannelNotifier` 方法：`send_markdown_detailed(content: str) -> DeliveryOutcome`（原 `send_markdown` 保留为 `outcome.state == "sent"` 的兼容包装）
  - `MultiChannelNotifier.send_channel_detailed(channel_key: str, content: str, *, priority: Literal["alert", "report"] = "report", log_kind: str = "report") -> DeliveryOutcome`
  - `MultiChannelNotifier.channel_webhook_hash(channel_key: str) -> str` / `channel_readiness() -> dict[str, bool]`
  - `ChannelRateLimiter`：滑动窗口共用限速（`wechat`/`dingtalk`: 告警优先，日报 ≤10 条/分钟；`feishu`: 日报 ≤30 条/分钟且 ≤2 条/秒；收到 429 或平台限流码 `45009`/`130101`/`11232` 时暂停整个渠道至退避截止）。

- [ ] **Step 1: Write failing tests in `tests/test_notifier_detailed_and_ratelimit.py`**
  - `test_exception_classification_strict_unknown_default`（覆盖 Review Focus #2 与 P0-5）：
    - `ConnectTimeout` / 内层 `NewConnectionError` / `NameResolutionError` → `failed(retryable=True)`；
    - `ConnectionError(ProtocolError("RemoteDisconnected"))` / `ReadTimeout` / `ChunkedEncodingError` / HTTP `502` / 200 返回 JSON 数组 `[]` 或缺少 `errcode` → `unknown(retryable=False)`；
    - `302` 重定向（验证请求传了 `allow_redirects=False`）与 `401`/`403` / 签名错业务码 → `failed(retryable=False)`；
    - `429`（带 `Retry-After: 45`）与企微 `45009` / 钉钉 `130101` / 飞书 `11232` → `failed(retryable=True, retry_after_seconds=...)`；
    - 自定义 Webhook `200` 或 `204` 无 body → `sent`。
  - `test_secret_values_redacts_json_custom_headers`（P1-11）：验证 JSON 格式自定义 Header 中的 Authorization Token 被完整脱敏。
  - `test_shared_rate_limiter_prioritizes_alerts_over_reports`（覆盖 Review Focus #5）：同分钟发满 10 条日报后第 11 条日报被限流返回等待时间，但同期实时告警（`priority="alert"`）仍被放行；触发渠道限流码后整渠道暂停。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_notifier_detailed_and_ratelimit.py -v`
  - Expected: FAIL (`DeliveryOutcome` / `send_channel_detailed` missing).

- [ ] **Step 3: Implement `DeliveryOutcome`, `send_markdown_detailed`, `ChannelRateLimiter`, and JSON header secret extraction**
  - 在 `wechat.py` 与 `notifiers.py` 中对全部 `requests.post` 强制加 `allow_redirects=False`，实现递归异常链检查函数 `_is_provably_unsent(exc)`，并将 `MultiChannelNotifier._secret_values()` 改为调用 `parse_custom_headers`。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_notifier_detailed_and_ratelimit.py tests/test_notifiers.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/integrations/notifiers.py app/integrations/wechat.py tests/test_notifier_detailed_and_ratelimit.py && git commit -m "feat(notifiers): add detailed delivery classification and alert-first rate limiter"`

---

## Phase 1A：后端巡检核心引擎、调度、报告与 API（后端负责方，`feat/snmp-inspection-backend`）

### Task 6: 独立只读巡检采集器（`collector.py`）

**Files:**
- Create: `app/core/snmp_inspection/collector.py`
- Test: `tests/test_snmp_inspection_collector.py`

**Interfaces:**
- Consumes: `readonly_guard` (Task 2), `snmp_check.walk_column_detailed` / `get_one_detailed` / `extend_engine_deadline` (Task 3), `MonitorEngine.lease_target` (Task 4), `ResultGate`
- Produces:
  - `ROLE_APPLICABLE_METRICS: dict[str, frozenset[str]]`（设计文档 §5.2 矩阵）
  - `collect_target_inspection(target: dict[str, Any], *, plan: dict[str, Any], settings: dict[str, Any], confirmation: dict[str, Any] | None, hmac_key: bytes, current_custom_profiles: list[dict[str, Any]], monitor: Any, deadline_mono: float, gate_ticket: Any | None = None, dual_sample_interval_s: float = 2.0) -> dict[str, Any]`
  - 返回单台标准化 `item` 字典（直接对应 `snmp_inspection_items` 列，含 `uptime_ticks`, `metrics_json` 三态结构 `{"value": ..., "state": "ok"|"unsupported"|"missing", ...}`, `collection_status`, `conclusion`, `tags_json`）。

- [ ] **Step 1: Write failing tests in `tests/test_snmp_inspection_collector.py`**
  - `test_two_phase_gate_aborts_before_vendor_oids_when_custom_template_unapproved`（覆盖 Review Focus #1）：确认后改动匹配的自定义模板，断言阶段 1 仅发 4 个 system GET，阶段 2 立即中止且记 `skipped`，绝不发厂商 OID。
  - `test_critical_port_unique_match_and_600_port_truncation`：600 口全 UP 截断在 512 行时，第 550 号关键口记 `UNREAD`（`warning` + `missing_metrics`，非 `abnormal`）；完整表找不到关键口记 `MISSING`（`data_incomplete`，非 Down）；`1/0/2` 面对 `1/0/2` 与 `1/0/20` 仅唯一匹配 `1/0/2`，歧义匹配记待核实。
  - `test_2s_dual_sample_64bit_bandwidth_and_per_minute_error_rate`：v2c 采 64 位 `ifHC*Octets` 算 Mbps 与 2s 错丢包增量折算 `/min` 速率（不修改 `snmp_check._PORT_COUNTER_CACHE`）；计数器回绕/下降标 `missing` 不补零；v1 带宽标 `unsupported`。
  - `test_other_role_with_no_applicable_metrics_is_data_incomplete_not_normal`：角色 `other` 且无匹配模板时，所有选中业务指标均 `unsupported`，断言结论为 `data_incomplete`。
  - `test_per_device_hard_timeout_45s_and_v2c_timeout_copy`：慢代理触发硬超时后快速返回 `failed`，v2c 文案含 `超时（也可能是团体字错误）`，光功率阈值按 `settings.snmp_ddm_low_rx_dbm` 重算。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_inspection_collector.py -v`
  - Expected: FAIL (`collector` missing).

- [ ] **Step 3: Implement `app/core/snmp_inspection/collector.py`**
  - 全程包裹 `monitor.lease_target` + `asyncio.wait_for(..., timeout=min(45.0, remaining_cutoff))`；双采样前调用 `extend_engine_deadline(engine, dual_sample_interval_s)`；写结果前校验 `gate_ticket` 有效。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_snmp_inspection_collector.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/core/snmp_inspection/collector.py tests/test_snmp_inspection_collector.py && git commit -m "feat(snmp-inspection): implement two-phase readonly collector with 64-bit bandwidth and 2s rate sampling"`

---

### Task 7: 结构化报告引擎与昨日同比（`report_builder.py`）

**Files:**
- Create: `app/core/snmp_inspection/report_builder.py`
- Test: `tests/test_snmp_inspection_report.py`

**Interfaces:**
- Consumes: `readonly_guard.redact_ip_addresses` (Task 2), `collector` item 结构 (Task 6)
- Produces:
  - `RESEND_PREFIX_RESERVE_BYTES = 80`
  - `CHANNEL_SEGMENT_LIMITS = {"wechat": ("bytes", 3600), "dingtalk": ("chars", 3500), "feishu": ("chars", 3500), "custom": ("chars", 3500), "preview": ("chars", 3500)}`
  - `compute_summary_counts(items: list[dict[str, Any]]) -> dict[str, int]`（硬断言 `planned == valid + failed + cutoff_incomplete + skipped` 与 `valid == abnormal + warning + data_incomplete + normal`）
  - `attach_yesterday_diffs(items: list[dict[str, Any]], prev_items: dict[str, dict[str, Any]], *, elapsed_seconds: float | None) -> list[dict[str, Any]]`（百分点差值 + 模 `2^32` 疑似重启检测 + 无基线标“不可比”）
  - `decide_delivery_mode(counts: dict[str, int], *, report_mode: str, send_when_all_normal: bool) -> Literal["suppressed_empty", "suppressed_normal", "all_normal_short", "summary", "detailed"]`
  - `render_report_segments(run: dict[str, Any], items: list[dict[str, Any]], *, channel: str, report_mode: str, hide_address: bool, max_segments: int = 6) -> list[dict[str, Any]]`
  - `prepend_resend_header(content: str, original_started_at: str) -> str`

- [ ] **Step 1: Write failing tests in `tests/test_snmp_inspection_report.py`**
  - `test_four_device_prd_sample_summary_and_detailed_counts_match`：复现 PRD §03 4 台组合（正常/预警/关键口异常/超时），断言模式 A 与模式 B 计数恒等、顺序正确、超时设备零旧指标。
  - `test_mode_b_all_normal_uses_short_report_and_empty_suppresses_push`：模式 B 全正常返回 `all_normal_short`；零目标/全跳过/全失败返回 `suppressed_empty`（永不返回“全部正常”）。
  - `test_mode_b_merges_devices_and_caps_at_max_segments`（覆盖 Review Focus #5）：传入 120 台设备，断言模式 B 段数严格 `<= 6`，异常/预警置顶展示，末尾附“其余正常设备请在本机执行记录查看”。
  - `test_reboot_detection_short_uptime_and_497_day_wrap`：昨日 1h → 今日 23h（间隔 24h）触发 `suspected_reboot`；昨日接近 `2^32 - 10000` → 今日回绕跨零不误报重启；昨日缺测不标恢复、百分比差使用“百分点”。
  - `test_full_redaction_covers_plan_group_port_and_omits_raw_sys_descr`：启用 `hide_address=1`，断言计划名/分组/设备名/端口/错误中的 IP 全部脱敏且原始 `sys_descr` 不出现；企微每段 UTF-8 字节 `<= 3600 - 80`。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_inspection_report.py -v`
  - Expected: FAIL (`report_builder` missing).

- [ ] **Step 3: Implement `app/core/snmp_inspection/report_builder.py`**
  - 严格对齐设计文档 §5.3 模板顺序、模 `2^32` 环上落差公式与分段预算预留逻辑。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_snmp_inspection_report.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/core/snmp_inspection/report_builder.py tests/test_snmp_inspection_report.py && git commit -m "feat(snmp-inspection): add structured report builder, yesterday diff and safe segmentation"`

---

### Task 8: 调度器、投递器、崩溃恢复、服务门面与 Local API 路由

**Files:**
- Create: `app/core/snmp_inspection/dispatcher.py`
- Create: `app/core/snmp_inspection/scheduler.py`
- Create: `app/core/snmp_inspection/service.py`
- Create: `app/web/routers/snmp_inspections.py`
- Modify: [alert.py](../../../app/core/alert.py#L316-L335)
- Modify: [assembly.py](../../../app/core/assembly.py#L75-L87)
- Modify: [runtime.py](../../../app/core/runtime.py#L105-L150)
- Modify: [local_app.py](../../../app/web/local_app.py#L285-L295)
- Modify: [targets.py](../../../app/web/routers/targets.py#L305-L330)
- Test: `tests/test_snmp_inspection_scheduler_and_api.py`

**Interfaces:**
- Consumes: Task 1–7 全部接口 + `MonitorRuntime.broadcast` / `_show_platform_message`
- Produces:
  - `SnmpInspectionService`（挂载为 `runtime.snmp_inspections`，由 `runtime.start_background()` 与 `runtime.shutdown()` 统一启停）
  - `build_snmp_inspections_router(runtime, edit_lock) -> APIRouter`（实现设计文档 §6 全部 16 条路由，静态路径先于 `{plan_id}` 注册；严禁挂载到 `readonly_app.py`）
  - `alert.py` 排除 `snmp_inspection:` 前缀事件被重启接管推群；`targets.py` 硬件替换同步更新 `targets` 范围计划的 `scope_refs_json`。

- [ ] **Step 1: Write failing tests in `tests/test_snmp_inspection_scheduler_and_api.py`**
  - `test_effective_from_prevents_backfill_on_new_plan_and_cross_midnight_keeps_plan_date`（覆盖 Review Focus #4）：10:00 启用 08:00 计划不补采不记 `missed`；23:58 启动 00:02 完成时 `plan_date` 为原日；单调时钟控制截止。
  - `test_pause_skip_then_resume_allows_single_in_window_catchup`（覆盖用户决策 6）：暂停期记 `skipped_paused`，恢复后仍在 60 分钟窗口内仅补采一次。
  - `test_crash_recovery_three_invariants`（P0-7）：(1) `completed + pending` 无投递行自动补建；(2) `running` 零投递最多重跑 1 次，第 2 次崩溃直接标 `failed`；(3) 滞留 `sending` 保守转 `unknown`，超过 `expires_at` 转 `failed: 已过期`。
  - `test_resend_uses_stored_snapshot_zero_snmp_and_guards_webhook_change`：对“立即巡检”批次补发到新勾选渠道零设备访问、带历史前缀；Webhook 地址变更时自动重试停止且补发需 `confirm_webhook_change=true`；失败段仅重发失败段最多 3 次。
  - `test_api_contract_four_decoupled_actions_and_readonly_app_isolation`：验证全部 16 条 `/api/local/snmp-inspections/*` 路由（含 `POST /readonly-revoke`、冲突检测、容量预警、预览零网络请求、测试推送零设备访问、硬件替换同步引用）以及 `readonly_app` 返回 404。
  - `test_local_only_platform_event_never_pushed_to_group_on_restart`（P1-2）：写入 `snmp_inspection:` 事件后重建 `AlertEngine`，断言不向机器人推群。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_inspection_scheduler_and_api.py -v`
  - Expected: FAIL (`service` / router missing).

- [ ] **Step 3: Implement `dispatcher.py`, `scheduler.py`, `service.py`, `routers/snmp_inspections.py` and wire into `alert.py`, `assembly.py`, `runtime.py`, `local_app.py`, `targets.py`**
  - 在 `dispatcher.py` 中：发起 HTTP 前必须完成 `claim_snmp_delivery`（落盘 `sending`），若 HTTP 成功但后写失败则记录内存 `_sent_ids` 避免同进程重发；同步写入 `notification_log` 摘要行。
  - 在 `runtime.shutdown()` 中按顺序先停 `snmp_inspections.stop()`，再停 `monitor.shutdown()`，最后关库。

- [ ] **Step 4: Run tests to verify pass**
  - Run: `pytest tests/test_snmp_inspection_scheduler_and_api.py tests/test_local_api.py tests/test_readonly_api.py -v`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add app/core/snmp_inspection/ app/web/routers/snmp_inspections.py app/core/alert.py app/core/assembly.py app/core/runtime.py app/web/local_app.py app/web/routers/targets.py tests/test_snmp_inspection_scheduler_and_api.py && git commit -m "feat(snmp-inspection): add scheduler, crash recovery, reliable dispatcher and local API"`

---

## Phase 1B：前端“自动巡检”工作台与只读确认联动（前端负责方，`feat/snmp-inspection-frontend`）

> [!NOTE]
> Phase 1B 仅改动 `frontend/`，与 Phase 1A 无任何共享文件冲突，API 契约（§6）锁定后即可并行开发，后端合入后做端到端联调。

### Task 9: 前端类型契约、API 封装、侧边栏导航与目标只读确认联动

**Files:**
- Modify: [monitor.ts](../../../frontend/src/types/monitor.ts)
- Create: `frontend/src/api/snmpInspections.ts`
- Modify: [router.ts](../../../frontend/src/router.ts)
- Modify: [SidebarNav.vue](../../../frontend/src/components/layout/SidebarNav.vue)
- Modify: [TargetsView.vue](../../../frontend/src/views/TargetsView.vue), [TargetEditSheet.vue](../../../frontend/src/components/targets/TargetEditSheet.vue), [monitor.ts (store)](../../../frontend/src/stores/monitor.ts)
- Create: `frontend/src/components/inspections/ReadonlyConfirmDialog.vue`
- Test: `frontend/src/__tests__/snmp_inspection_readonly.spec.ts`

**Interfaces:**
- Consumes: `frontend/src/api/client.ts` (`api`), 设计文档 §6 全部 API 契约
- Produces:
  - TypeScript 接口：`SnmpReadonlyStatus`, `SnmpInspectionPlan`, `SnmpInspectionRun`, `SnmpInspectionItem`, `SnmpInspectionDelivery`, `SnmpReportSegment`, `PlanConflictResult`
  - `snmpInspectionsApi`（覆盖 16 个后端端点）
  - 路由 `/inspections`（`meta: { title: "自动巡检", localOnly: true }`）与 `ReadonlyConfirmDialog.vue`

- [ ] **Step 1: Write failing Vitest tests in `frontend/src/__tests__/snmp_inspection_readonly.spec.ts`**
  - 验证本地模式侧边栏显示“自动巡检”，局域网只读模式隐藏且访问 `/inspections` 重定向至 `/noc`。
  - 验证 SNMP 目标展示 `只读已确认` / `待确认只读` / `凭据变更需重确认` 徽章，点击确认调用 `POST /snmp-inspections/readonly-confirm`，撤销调用 `POST /snmp-inspections/readonly-revoke`。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `cd frontend && npx vitest run src/__tests__/snmp_inspection_readonly.spec.ts`
  - Expected: FAIL。

- [ ] **Step 3: Implement types, API client, router/sidebar update, store SSE listeners, and `ReadonlyConfirmDialog.vue`**

- [ ] **Step 4: Run tests and typecheck**
  - Run: `cd frontend && npx vitest run src/__tests__/snmp_inspection_readonly.spec.ts && npm run typecheck`
  - Expected: PASS。

- [ ] **Step 5: Commit**
  - `git add frontend/ && git commit -m "feat(frontend): add SNMP inspection route, API client and readonly confirmation UI"`

---

### Task 10: 前端“自动巡检”三分区工作台（计划 / 执行记录 / 报告预览）

**Files:**
- Create: `frontend/src/views/InspectionsView.vue`
- Create: `frontend/src/components/inspections/InspectionPlanSheet.vue`
- Create: `frontend/src/components/inspections/InspectionRunDetailSheet.vue`
- Create: `frontend/src/components/inspections/InspectionPreviewPanel.vue`
- Test: `frontend/src/__tests__/snmp_inspections_view.spec.ts`

**Interfaces:**
- Consumes: `snmpInspectionsApi`, `ReadonlyConfirmDialog.vue`, `Nm*` 组件库
- Produces: 完整“自动巡检”工作台（三 Tab + 计划编辑抽屉 + 批次详情抽屉 + 预览面板）

- [ ] **Step 1: Write failing Vitest tests in `frontend/src/__tests__/snmp_inspections_view.spec.ts`**
  - 空状态展示“每天早班巡检”一键模板按钮并调用 `/plans/template/morning`。
  - 计划编辑抽屉实时展示时间含义说明条（如 `08:00 开始采集，最晚 08:05 汇总`）、已确认/未确认设备计数、保存前调用 `/plans/check-conflict` 弹出旧综合日报冲突提示与容量预警。
  - 四大操作严格解耦：立即巡检（默认 `send_after: false`）、预览报告（显示“预览不会向任何机器人发送消息”）、测试推送、执行记录中“仅补发失败段”及含 `unknown`/Webhook 变更时的二次确认弹窗。
  - 执行记录支持按日期、计划、`collection_status` 与 `delivery_status` 筛选。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `cd frontend && npx vitest run src/__tests__/snmp_inspections_view.spec.ts`
  - Expected: FAIL。

- [ ] **Step 3: Implement `InspectionsView.vue` and its three subcomponents**

- [ ] **Step 4: Run full frontend tests, typecheck, and production build**
  - Run: `cd frontend && npm run test && npm run typecheck && npm run build`
  - Expected: 全部 PASS 且静态构建产物无错误。

- [ ] **Step 5: Commit**
  - `git add frontend/ && git commit -m "feat(frontend): build SNMP auto-inspection workbench (plans, runs, preview)"`

---

## Phase 2：平台工程集成、迁移清理与 S0–S5 全量验收（平台集成负责方 & 测试复核负责方）

### Task 11（平台集成负责方，`feat/snmp-inspection-platform`）: 历史清理、回退导出、v4→v5 迁移与 Windows 集成验证

**Files:**
- Modify: [history_cleanup.py](../../../app/utils/history_cleanup.py#L74-L120)
- Modify: [rollback_export.py](../../../app/utils/rollback_export.py#L33-L49)
- Test: `tests/test_snmp_inspection_platform.py`

**Interfaces:**
- Consumes: `app.utils.database.cleanup_snmp_inspections(connection, now_iso, batch_limit=..., stop=..., turn=...)` (Task 1), `upgrade_guard.ensure_upgrade_safe`, `db_migration`
- Produces: `Cleanup.run()` 集成巡检清理、`rollback_export._TABLES` 含脱敏巡检导出、Windows 全量检查绿灯。

- [ ] **Step 1: Write failing tests in `tests/test_snmp_inspection_platform.py`**
  - `test_history_cleanup_runs_snmp_inspection_purge_in_short_batches`：验证 `Cleanup.run()` 清理已过 `purge_after` 的巡检批次且保留 `running`/待投递批次。
  - `test_rollback_export_includes_inspection_tables_without_fingerprints`：验证回退导出 CSV 包含巡检记录但不含 `credential_fingerprint` 或 `approved_custom_profiles_json`（覆盖 P2-3）。
  - `test_v4_to_v5_upgrade_guard_and_cross_machine_db_copy`（覆盖 Review Focus #3）：模拟 v4.2.0 升级到 v5 库并把库拷至无 `.snmp_ro_hmac.key` 的新目录，验证升级无损且旧确认全部自动失效。

- [ ] **Step 2: Run test to verify it fails**
  - Run: `pytest tests/test_snmp_inspection_platform.py -v`
  - Expected: FAIL。

- [ ] **Step 3: Wire `history_cleanup.py` and `rollback_export.py`, then verify Windows handles/timezones**

- [ ] **Step 4: Run targeted & full project checks on Windows**
  - Run: `pytest tests/test_snmp_inspection_platform.py -v && python scripts/run_all_checks.py`
  - Expected: 全部 PASS。

- [ ] **Step 5: Commit**
  - `git add app/utils/history_cleanup.py app/utils/rollback_export.py tests/test_snmp_inspection_platform.py && git commit -m "feat(platform): integrate SNMP inspection cleanup, rollback export and v5 upgrade checks"`

---

### Task 12（测试复核负责方，`feat/snmp-inspection-qa`）: S0 全仓库安全证据与 S1–S5 验收矩阵回归测试及代码复核

**Files:**
- Create: `tests/test_snmp_s0_readonly_evidence.py`
- Create: `tests/test_snmp_s1_s5_acceptance_matrix.py`

**Interfaces:**
- Consumes: Task 1–11 完整集成代码、`tests/_snmp_agent.py`、`tests/_snmp_v3_agent.py`
- Produces: 可重复执行的 S0–S5 验收证据测试套件 + 书面代码复核报告（确认零 P0/P1 遗留）。

- [ ] **Step 1: Write S0 static AST & simulated-agent zero-SET tests in `tests/test_snmp_s0_readonly_evidence.py`**
  - 扫描整个 `app/`（含 `endpoint_locator.py`、`snmp_check.py`、`snmp_inspection/*`）的 AST，断言从 `pysnmp` 仅导入 `{getCmd, nextCmd, bulkCmd}` 等白名单符号，零 `setCmd`/`SetRequestPDU`。
  - 覆盖 v1、v2c、v3（`MockSnmpV3Agent` `authPriv`）、超时、拒绝访问、越界 OID、含未知/写字段请求：断言非法请求发包前拒绝（入站 0 包），合法请求入站 `SET == 0`，全部日志/报表/响应零凭据泄露。

- [ ] **Step 2: Write full S1–S5 acceptance matrix tests in `tests/test_snmp_s1_s5_acceptance_matrix.py`**
  - 4 台模拟设备端到端巡检（1 正常 + 1 CPU 92% 预警 + 1 关键口 Down 异常 + 1 超时失败）→ 验证模式 A/B 计数恒等、无昨日正常值冒充。
  - 全正常（模式 A & B 均发短报）、零目标、全跳过、全失败（不推群仅本机告警）、空分组、跨午夜、重启幂等、崩溃重跑上限 1 次、全局暂停与恢复补采、渠道 A 成功 + 渠道 B 第 2 段失败仅重试 B 第 2 段、限流整渠道暂停、`unknown` 禁重发、预览零网络请求、补发零设备访问。

- [ ] **Step 3: Run full test suite & perform code review**
  - Run: `pytest tests/test_snmp_s0_readonly_evidence.py tests/test_snmp_s1_s5_acceptance_matrix.py -v`
  - Expected: 全部 PASS，并产出结构化代码复核报告（验证零遗留 P0/P1）。

- [ ] **Step 4: Commit**
  - `git add tests/test_snmp_s0_readonly_evidence.py tests/test_snmp_s1_s5_acceptance_matrix.py && git commit -m "test(snmp-inspection): add S0 readonly evidence and S1-S5 acceptance matrix suite"`

---

## Execution & Merge Gate

1. **派工顺序**：
   - 第一批：派后端负责方 启动 **Phase 0（Task 1–5）**；Phase 0 提交并核验绿灯后，立即启动 **Phase 1A（后端负责方 Task 6–8）** 与 **Phase 1B（前端负责方 Task 9–10）** 并行推进。
   - 第二批：前后端功能分支集成到临时联调分支后，派 **平台集成负责方（Task 11）** 做平台/迁移/Windows 联调验证，随后派 **测试复核负责方（Task 12）** 做 S0 证据与 S1–S5 全量验收及代码复核。
2. **合并审批规则**：
   - 全部 12 项验收通过后可合并至 `dev`；
   - **合并到 `main`** 与 **正式发布** 分别必须等待用户对当次操作明确确认。
