# 网哨（NetworkMonitor）苹果风格 Web 桌面界面改造实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将网哨桌面工作台、监控大屏与局域网只读大屏统一重构为基于 FastAPI 双实例后台 + Vue 3 苹果风格前端 + 独立桌面窗口子进程的离线跨平台系统，完整保留现有全部运维功能并在最后阶段安全移除旧 Tkinter 界面。

**Architecture:** 后台常驻守护进程通过 `MonitorRuntime`（`RLock` + Copy-on-Write 快照）集中持有监控状态、配置与本机声光告警，并同时驱动两个物理隔离的 uvicorn 服务：始终仅监听 `127.0.0.1` 随机端口的本机管理服务（经 `0600` 本地一次性引导页换取 `HttpOnly; SameSite=Strict` 会话并强制三重写接口校验）与按需启用的局域网只读服务（仅挂载 4 个脱敏只读接口）。桌面窗口通过极速分流的 `--ui-window` 子进程运行 `pywebview`（缺失运行时自动降级系统浏览器 `--app=` 模式），前后端通过 SSE + 5 秒轮询回退保持实时同步。

**Architecture Diagram:**

```mermaid
flowchart TD
    subgraph Daemon["网哨后台守护进程 (常驻)"]
        ME["MonitorEngine (探测线程池 + pause/resume)"]
        RT["MonitorRuntime (RLock 状态快照 / 声光告警 / SSE 广播)"]
        TRAY["TrayIcon (pystray 后台线程)"]
        LOCAL_API["本机管理 uvicorn (127.0.0.1:随机端口)"]
        LAN_API["局域网只读 uvicorn (按配置启用, 默认 8765)"]
        DB[("SQLite data/monitor.db & config/*.json")]

        ME -->|"检测与巡检事件"| RT
        RT <-->|"同步线程池读写"| DB
        TRAY <-->|"启停 / 唤醒窗口"| RT
        LOCAL_API <-->|"三重鉴权读写 + SSE + 流式诊断"| RT
        LAN_API -->|"4 个脱敏只读接口"| RT
    end

    subgraph WindowProc["独立界面窗口子进程 (--ui-window)"]
        BOOT["0600 本地 bootstrap.html 一次性换取会话"]
        WV["pywebview (WebView2 / WebKitGTK) 或系统浏览器 --app="]
        VUE["Vue 3 + Reka UI + ECharts (苹果风格工作台 & #090B10 大屏)"]
        BOOT --> WV --> VUE
    end

    LAN_CLIENT["局域网浏览器 / 大屏机"]

    VUE <-->|"HTTP + SSE (127.0.0.1)"| LOCAL_API
    LAN_CLIENT -->|"PIN 登录 + 只读轮询"| LAN_API
```

**Tech Stack:** Python 3.10+（推荐 3.13）、FastAPI、uvicorn、anyio、python-multipart、httpx（测试）、pystray、PyInstaller；Vue 3、TypeScript、Vite、Pinia、Reka UI、ECharts、Lucide Icons、Vitest；pywebview（WebView2 / WebKitGTK + 系统浏览器 `--app=` 退路）。

**Spec:** [2026-12-04-web-ui-design.md](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/docs/superpowers/specs/2026-12-04-web-ui-design.md) & 视觉画板基线 [2026-12-04-web-ui-prototype.html](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/docs/superpowers/specs/2026-12-04-web-ui-prototype.html)

## Global Constraints

- **100% 纯内网离线与零外链**：前端脚本、样式、Lucide 图标、ECharts 按需模块与内置 `.wav` 提示音全部打包进本地产物；严禁请求任何外网 CDN、字体或统计接口。
- **跨平台与安装零阻断**：同时支持 Windows 10/11 x64、银河麒麟 V10 `amd64` 与 `arm64`；安装版采用 PyInstaller `onedir` 目录模式消除子进程解压延迟，另提供便携单文件版；麒麟 `.deb` 将 `webkit2gtk` 与音频工具放入 `Recommends` 而非 `Depends`。
- **宽松开源许可证**：项目为 Apache 2.0，新增 Python 与前端依赖必须为 MIT、BSD、Apache 2.0 或 ISC 许可。
- **配置与数据库 100% 向后兼容**：`config/*.json` 与 `data/monitor.db` 格式保持兼容，从 v4.0.1 覆盖升级不丢配置、加密 SSH 凭据、配置备份快照与历史数据。
- **守护进程独立性**：关闭或刷新界面窗口绝不中断后台检测、定时任务与本机声光告警；所有同步 SQLite / SNMP / SSH 操作在 FastAPI 中必须走线程池，严禁阻塞 asyncio/SSE 事件循环。
- **设计视觉锁定**：严格对齐 [2026-12-04-web-ui-prototype.html](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/docs/superpowers/specs/2026-12-04-web-ui-prototype.html)——浅色工作台 `#F5F5F7`、深曜石沉浸大屏 `#090B10`、正文 `14px` + 等宽数字 `tabular-nums`、正常状态不铺行底色、状态“形状 + 颜色”双重编码、`< 1536px` 右侧抽屉采用浮层遮罩（Overlay Sheet）。

## Review Focus

1. **脱敏掩码回传覆盖真实密钥**：前端读取已配置的 Webhook / SNMP Community & v3 Key / 局域网访问密码时收到 `"******"` 掩码，若用户未修改该字段直接保存，后端必须保留原密钥而非把 `"******"` 落盘（由 Task 5 测试覆盖）。
2. **Linux PyInstaller `LD_LIBRARY_PATH` 污染与 `flock` 句柄泄漏**：打包运行态下启动外部浏览器、SSH 终端、`ping`、`paplay` 或窗口子进程时，若不还原 `LD_LIBRARY_PATH_ORIG` 并设置 `close_fds=True`，会导致系统 GTK/WebKit 程序崩溃及后台退出后单实例锁不释放（由 Task 2 测试覆盖）。
3. **本机管理写接口遭遇跨站 CSRF 或 DNS 重绑定**：即便请求源自 `127.0.0.1` 且携带有效会话 Cookie，只要 `Host` 不等于 `127.0.0.1:<local_port>`、缺少 `X-NM-Requested-With: 1` 头、或 `Origin` 不匹配，必须拒绝并返回 `403`（由 Task 4 测试覆盖）。
4. **流式诊断参数注入与断连孤儿进程**：持续 Ping / 路由追踪传入 `-w` 等以连字符开头的伪参数或非法主机名必须返回 `400`，且客户端断开流或超出 2 个并发上限时必须立即终止系统子进程（由 Task 4 测试覆盖）。
5. **暂停监控期间跨定时窗口误触发交换机 SSH 备份**：全局暂停期间必须跳过主动探测与定时 SSH 配置备份，但到期日报仍须发送并在正文注明暂停时段（由 Task 1 测试覆盖）。

---

### Task 1: 抽离纯模型/托盘模块并实现 `MonitorEngine` 暂停语义（阶段 1a）

**Files:**
- Create: `app/core/target_schema.py`
- Create: `app/core/tray.py`
- Modify: [app/gui/config_dialog.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/gui/config_dialog.py)
- Modify: [app/gui/tray.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/gui/tray.py)
- Modify: [app/core/monitor.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/core/monitor.py#L83-L260)
- Modify: [app/core/daily_report.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/core/daily_report.py)
- Test: `tests/test_monitor_pause_and_schema.py`

**Interfaces:**
- Produces:
  - `app.core.target_schema`: `DEFAULT_GROUP: str`, `DEVICE_ROLE_LABELS: dict[str, str]`, `extract_host(address: str) -> str`, `normalize_target(raw: dict[str, Any]) -> dict[str, Any]`（无任何 `tkinter` 导入，`app/gui/config_dialog.py` 改为从此模块 re-export 以兼容现有代码）。
  - `app.core.tray`: `TrayIcon(show_window, quit_app, logger, toggle_pause=None)`（支持可选“暂停监控 / 恢复监控”动态菜单项，`app/gui/tray.py` 改为 re-export）。
  - `MonitorEngine.pause(now: datetime | None = None) -> None`, `MonitorEngine.resume(now: datetime | None = None) -> None`, `MonitorEngine.is_paused: bool`, `MonitorEngine.paused_at: datetime | None`, `MonitorEngine.paused_summary_for_date(day: date) -> str`。

- [ ] **Step 1: 编写失败单元测试 `tests/test_monitor_pause_and_schema.py`**

```python
import datetime as dt
import importlib
import sys
import unittest
from unittest import mock


class SchemaAndPauseTests(unittest.TestCase):
    def test_target_schema_has_no_tkinter_dependency(self) -> None:
        with mock.patch.dict(sys.modules, {"tkinter": None}):
            mod = importlib.import_module("app.core.target_schema")
            item = mod.normalize_target({"name": "核心交换机", "address": "10.0.0.1", "check_type": "ping"})
            self.assertEqual(item["group"], mod.DEFAULT_GROUP)
            self.assertEqual(mod.extract_host("https://10.0.0.2:8443/login"), "10.0.0.2")

    def test_pause_skips_checks_and_scheduled_backup_but_annotates_daily_report(self) -> None:
        from app.core.daily_report import build_daily_report
        from app.core.monitor import MonitorEngine

        backup_cb = mock.Mock()
        notifier = mock.Mock()
        notifier.send_markdown.return_value = True
        alert_engine = mock.Mock(settings={"daily_report_enabled": True, "daily_report_time": "08:00",
                                           "config_backup_enabled": True, "config_backup_time": "02:30"})
        alert_engine.notifier = notifier
        db = mock.Mock()
        db.get_setting_state.return_value = None
        db.get_dashboard_snapshot.return_value = {
            "status_counts": {"total": 1, "up": 1, "down": 0, "unknown": 0},
            "exceptions": [], "trends": [], "today_inspection": {"status": "not_started", "total": 0},
            "targets": [],
        }
        engine = MonitorEngine(
            [{"name": "GW", "address": "127.0.0.1", "check_type": "ping", "interval": 5, "enabled": True}],
            db, alert_engine, mock.Mock(), mock.Mock(), config_backup_callback=backup_cb,
        )
        t0 = dt.datetime(2026, 12, 5, 2, 0, 0)
        engine.pause(now=t0)
        self.assertTrue(engine.is_paused)
        self.assertEqual(engine.paused_at, t0)
        # Review Focus #5: 暂停期间跨过 02:30 不得触发定时 SSH 配置备份
        engine._maybe_run_scheduled_tasks(dt.datetime(2026, 12, 5, 2, 35, 0))
        backup_cb.assert_not_called()
        # 但跨过 08:00 时日报仍发送且包含暂停时段说明
        summary = engine.paused_summary_for_date(dt.date(2026, 12, 5), now=dt.datetime(2026, 12, 5, 8, 5, 0))
        self.assertIn("02:00", summary)
        md = build_daily_report(db.get_dashboard_snapshot.return_value, [], paused_note=summary)
        self.assertIn("暂停", md)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_monitor_pause_and_schema -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.core.target_schema'`

- [ ] **Step 3: 实现 `app/core/target_schema.py`、`app/core/tray.py` 与 `MonitorEngine` 暂停调度逻辑**

将 `DEFAULT_GROUP`、`DEVICE_ROLE_LABELS`、`extract_host`、`normalize_target` 迁至 `app/core/target_schema.py`；将 `TrayIcon` 迁至 `app/core/tray.py` 并支持可选 `toggle_pause` 回调；在 `MonitorEngine` 中增加 `_paused` 状态与当日暂停区间记录列表，使 `_run` 主循环在 `_paused=True` 时不派发目标探测、在定时任务检查中跳过 `_config_backup_callback` 但照常执行 `cleanup_history` 与携带 `paused_note` 的 `build_daily_report`。

- [ ] **Step 4: 运行单测与现有套件确认通过**

Run: `python -B -m unittest tests.test_monitor_pause_and_schema tests.test_daily_report_scheduler tests.test_core -v`
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add app/core/target_schema.py app/core/tray.py app/gui/config_dialog.py app/gui/tray.py app/core/monitor.py app/core/daily_report.py tests/test_monitor_pause_and_schema.py
git commit -m "feat(core): add pause semantics to MonitorEngine and decouple target schema/tray from tkinter"
```

---

### Task 2: Linux 动态库净化子进程工具、内置提示音与 `MonitorRuntime` 核心解耦（阶段 1b）

**Files:**
- Create: `app/utils/proc_env.py`
- Create: `assets/alert_beep.wav`
- Create: `app/core/sound.py`
- Create: `app/core/runtime.py`
- Modify: [app/gui/main_window.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/gui/main_window.py)
- Modify: [app/main.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/main.py)
- Test: `tests/test_runtime_and_proc_env.py`

**Interfaces:**
- Consumes: `MonitorEngine`, `DesktopAlertPolicy`, `TrayIcon`, `ConfigManager`, `MonitorDatabase`
- Produces:
  - `app.utils.proc_env`: `clean_subprocess_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]`, `spawn_clean(args: Sequence[str], **kwargs) -> subprocess.Popen`
  - `app.core.sound`: `play_alert_beep(logger: logging.Logger) -> None`
  - `app.core.runtime.MonitorRuntime`:
    - `start_background() -> None`, `shutdown() -> None`
    - `get_state_snapshot() -> dict[str, Any]`（线程安全 Copy-on-Write 返回 `targets`, `settings`, `topology_positions`, `monitoring_running`, `paused`, `paused_at`, `active_alerts`, `inspection_state`, `storage_errors`）
    - `update_targets(targets: list[dict[str, Any]]) -> None`, `update_settings(settings: dict[str, Any]) -> None`, `save_topology_positions(positions: dict[str, dict[str, float]]) -> None`
    - `pause_monitoring() -> None`, `resume_monitoring() -> None`, `check_all_now() -> None`, `start_website_inspection(retry_only: bool = False) -> None`
    - `subscribe_events() -> tuple[int, queue.Queue[dict[str, Any]]]`, `unsubscribe_events(sub_id: int) -> None`

- [ ] **Step 1: 编写失败单元测试 `tests/test_runtime_and_proc_env.py`**

```python
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class ProcEnvAndRuntimeTests(unittest.TestCase):
    def test_clean_subprocess_env_restores_ld_library_path_orig_on_linux(self) -> None:
        # Review Focus #2: 防止 PyInstaller _MEIPASS 动态库污染 WebKitGTK 与外部程序
        from app.utils.proc_env import clean_subprocess_env, spawn_clean

        dirty = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/tmp/_MEI123", "LD_LIBRARY_PATH_ORIG": "/usr/lib"}
        with mock.patch("sys.platform", "linux"):
            cleaned = clean_subprocess_env(dirty)
            self.assertEqual(cleaned["LD_LIBRARY_PATH"], "/usr/lib")
            cleaned_empty = clean_subprocess_env({"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/tmp/_MEI123"})
            self.assertNotIn("LD_LIBRARY_PATH", cleaned_empty)
            with mock.patch("subprocess.Popen") as popen_mock:
                spawn_clean(["paplay", "beep.wav"], env=dirty)
                _, kwargs = popen_mock.call_args
                self.assertTrue(kwargs["close_fds"])
                self.assertEqual(kwargs["env"]["LD_LIBRARY_PATH"], "/usr/lib")

    def test_runtime_processes_events_delivers_alert_and_broadcasts_thread_safely(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            ev_q: queue.Queue[dict] = queue.Queue()
            settings = {**DEFAULT_SETTINGS, "failure_threshold": 1, "desktop_alert_sound_enabled": True}
            targets = [{"name": "CoreSW", "address": "10.0.0.1", "check_type": "ping", "enabled": True, "alert_enabled": True}]
            monitor = mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=targets)
            tray = mock.Mock()
            with mock.patch("app.core.runtime.play_alert_beep") as beep_mock:
                rt = MonitorRuntime(
                    config=cfg, database=db, monitor=monitor, alert_engine=mock.Mock(settings=settings),
                    notifier=mock.Mock(), event_queue=ev_q, logger=mock.Mock(),
                    targets=targets, settings=settings, tray=tray,
                )
                sub_id, sub_q = rt.subscribe_events()
                rt.start_background()
                try:
                    ev_q.put({"event": "result", "target": targets[0], "result": {"status": "down", "error_msg": "timeout"}})
                    pushed = sub_q.get(timeout=3.0)
                    self.assertEqual(pushed["type"], "state_changed")
                    snap = rt.get_state_snapshot()
                    self.assertIn("CoreSW|10.0.0.1|ping", snap["active_alerts"])
                    beep_mock.assert_called_once()
                finally:
                    rt.unsubscribe_events(sub_id)
                    rt.shutdown()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_runtime_and_proc_env -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.utils.proc_env'`

- [ ] **Step 3: 实现 `proc_env.py`、内置 `< 20 KB` `assets/alert_beep.wav`、`sound.py` 与 `MonitorRuntime`，并将 `MainWindow` / `app/main.py` 接入 `MonitorRuntime`**

使用标准库 `wave` 生成一段 180ms 8kHz 单声道 880Hz 短提示音保存至 `assets/alert_beep.wav`（约 3 KB）；在 `MonitorRuntime` 中使用 `threading.RLock` 维护 Copy-on-Write 状态快照与后台事件消费线程；将 `MainWindow` 改为订阅 `MonitorRuntime` 并委托读写配置，移除 `app/main.py` 中的 `WebStateHolder` 定时拷贝循环，确保旧 Tkinter 界面在阶段 1~4 完全无损运行。

- [ ] **Step 4: 运行全量检查验证阶段 1 里程碑绿灯**

Run: `python scripts/run_all_checks.py --no-smoke`
Expected: PASS（语法编译、ruff、全部现有与新增单元测试通过）

- [ ] **Step 5: 提交代码**

```bash
git add assets/alert_beep.wav app/utils/proc_env.py app/core/sound.py app/core/runtime.py app/gui/main_window.py app/main.py tests/test_runtime_and_proc_env.py
git commit -m "feat(runtime): extract headless MonitorRuntime with RLock snapshots and clean Linux audio/subprocess env"
```

---

### Task 3: 安装 FastAPI 依赖并迁移局域网只读服务至 `app/web/readonly_app.py`（阶段 2a）

**Files:**
- Modify: [requirements.txt](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/requirements.txt)
- Create: `app/web/__init__.py`
- Create: `app/web/security_shared.py`
- Create: `app/web/readonly_app.py`
- Test: `tests/test_fastapi_readonly.py`

**Interfaces:**
- Consumes: `MonitorRuntime.get_state_snapshot()`, `MonitorDatabase.get_dashboard_snapshot()`, `app.core.topology.build_topology_graph`, `app.core.ops_reports.build_ops_report_data`
- Produces:
  - `app.web.security_shared`: `is_loopback_host(host: str) -> bool`, `exposed_without_password_message(host: str) -> str`, `content_security_policy(script_nonce: str | None = None) -> str`, `PinSessionGuard`（含 5 次失败锁定 300 秒与 `nm_ro_session` `HttpOnly; SameSite=Lax` Cookie 校验）, `sanitize_lan_targets(targets, snapshot) -> list[dict[str, Any]]`（严格剔除一切密钥并额外剔除 `owner` 字段）。
  - `app.web.readonly_app.create_readonly_app(get_state: Callable[[], dict[str, Any]], password: str, static_dir: Path | None = None) -> FastAPI`：仅挂载 `/login`, `/logout`, `/api/health`, `/api/overview`, `/api/targets`, `/api/topology`, `/api/incidents` 与静态前端只读入口。

- [ ] **Step 1: 更新 `requirements.txt` 并安装新增依赖**

在 `requirements.txt` 中增加 `fastapi>=0.115.0,<1.0.0`、`uvicorn>=0.30.0,<1.0.0`、`python-multipart>=0.0.9,<1.0.0`、`httpx>=0.27.0,<1.0.0`，并在当前虚拟环境中安装确认可用。

- [ ] **Step 2: 编写失败测试 `tests/test_fastapi_readonly.py`**

```python
import unittest
from fastapi.testclient import TestClient


class FastApiReadonlyTests(unittest.TestCase):
    def _state(self) -> dict:
        target = {
            "name": "核心交换机", "address": "10.0.0.1", "check_type": "snmp",
            "snmp_community": "secret_ro", "snmp_v3_auth_key": "priv_key",
            "owner": "张工 13800000000", "location": "A01", "enabled": True,
        }
        return {
            "targets": [target],
            "settings": {"wechat_webhook": "https://qyapi.weixin.qq.com/secret"},
            "snapshot": {
                "status_counts": {"total": 1, "up": 1, "down": 0, "unknown": 0},
                "targets": [{"key": "核心交换机|10.0.0.1|snmp", "status": "up", "latency": 1.5}],
                "exceptions": [], "trends": [], "hourly_history": {"hours": [], "buckets": []},
                "today_inspection": {"status": "not_started", "total": 0},
            },
            "topology_positions": {},
            "monitoring_running": True,
            "database": None,
        }

    def test_lan_readonly_strips_secrets_and_owner_and_has_zero_write_routes(self) -> None:
        from app.web.readonly_app import create_readonly_app

        client = TestClient(create_readonly_app(self._state, password="2468"))
        # 未登录拦截
        self.assertEqual(client.get("/api/targets").status_code, 401)
        # 错误密码 5 次触发 429 锁定
        for _ in range(5):
            client.post("/login", data={"password": "wrong"})
        self.assertEqual(client.post("/login", data={"password": "2468"}).status_code, 429)

        client2 = TestClient(create_readonly_app(self._state, password="2468"))
        login_res = client2.post("/login", data={"password": "2468"}, follow_redirects=False)
        self.assertIn(login_res.status_code, (302, 303))
        self.assertIn("HttpOnly", login_res.headers.get("set-cookie", ""))
        rows = client2.get("/api/targets").json()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("snmp_community", rows[0])
        self.assertNotIn("owner", rows[0])
        # 任何管理写路径在局域网只读实例上必须不存在或被拒绝 (404/405)
        self.assertIn(client2.post("/api/targets", json={"name": "x"}).status_code, (404, 405))
        self.assertIn(client2.put("/api/settings", json={}).status_code, (404, 405))
```

- [ ] **Step 3: 运行测试确认失败**

Run: `python -B -m unittest tests.test_fastapi_readonly -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.web'`

- [ ] **Step 4: 实现 `app/web/security_shared.py` 与 `app/web/readonly_app.py`**

所有读数据路由声明为同步 `def`（避免 SQLite 7 天故障聚合阻塞事件循环）；中间件统一注入 `content_security_policy` 头；当 `static_dir` 尚未构建前端产物时回退现有内嵌只读页面，构建后直接托管前端只读大屏视图（注入 `window.__NM_MODE__ = "readonly"`）。

- [ ] **Step 5: 运行测试并提交**

Run: `python -B -m unittest tests.test_fastapi_readonly tests.test_web_inspection tests.test_web_dashboard_exposure -v`
Expected: PASS

```bash
git add requirements.txt app/web/__init__.py app/web/security_shared.py app/web/readonly_app.py tests/test_fastapi_readonly.py
git commit -m "feat(web): add FastAPI LAN read-only app with PIN lockout, CSP, and owner/secret stripping"
```

---

### Task 4: 本机一次性引导认证、三重写接口守卫、SSE 推送与流式诊断管理器（阶段 2b）

**Files:**
- Create: `app/web/local_auth.py`
- Create: `app/web/diag_stream.py`
- Test: `tests/test_local_auth_and_diag_stream.py`

**Interfaces:**
- Consumes: `app.utils.netutil.is_safe_host_argument`, `app.utils.proc_env.spawn_clean`
- Produces:
  - `LocalAuthManager(expected_port: int)`:
    - `issue_bootstrap_file(runtime_dir: Path) -> Path`（生成 60s 有效单次 `bootstrap_code` 与 `0600` 权限的 `bootstrap.html`，自动 `POST http://127.0.0.1:<port>/api/auth/bootstrap`）
    - `exchange_bootstrap_code(code: str) -> str | None`（单次兑换会话 ID，再次使用立即返回 `None`）
    - `verify_request(request: Request) -> None`（校验客户端 IP 为 `127.0.0.1`、`Host == f"127.0.0.1:{expected_port}"`、有效 `nm_local_session` Cookie；若方法为 `POST`/`PUT`/`PATCH`/`DELETE` 且非 `/api/auth/bootstrap`，额外强制校验 `X-NM-Requested-With == "1"` 且 `Origin == f"http://127.0.0.1:{expected_port}"`）
  - `LiveDiagManager(max_concurrent: int = 2)`:
    - `start_task(kind: Literal["ping", "traceroute"], host: str) -> str`（校验 `is_safe_host_argument`，超上限抛 ` RuntimeError`，返回 `task_id`）
    - `stream_lines(task_id: str) -> AsyncIterator[str]`（退出或客户端断开时自动 `stop_task(task_id)`）
    - `stop_task(task_id: str) -> bool`, `shutdown_all() -> None`

- [ ] **Step 1: 编写失败测试 `tests/test_local_auth_and_diag_stream.py`**

```python
import os
import sys
import tempfile
import unittest
from pathlib import Path
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient


class LocalAuthAndDiagTests(unittest.TestCase):
    def test_bootstrap_is_one_time_survives_refresh_and_blocks_csrf_and_rebinding(self) -> None:
        # Review Focus #3: F5 刷新不断权，但缺少自定义头、Origin 不符或 Host 重绑定一律 403
        from app.web.local_auth import LocalAuthManager, mount_bootstrap_routes

        auth = LocalAuthManager(expected_port=18765)
        app = FastAPI()
        mount_bootstrap_routes(app, auth)

        @app.get("/api/local/ping-auth", dependencies=[Depends(auth.verify_request)])
        def read_ok() -> dict:
            return {"ok": True}

        @app.post("/api/local/mutate", dependencies=[Depends(auth.verify_request)])
        def write_ok() -> dict:
            return {"mutated": True}

        with tempfile.TemporaryDirectory() as tmp:
            boot_file = auth.issue_bootstrap_file(Path(tmp))
            if sys.platform != "win32":
                self.assertEqual(oct(os.stat(boot_file).st_mode & 0o777), "0o600")
            code = auth._peek_latest_code_for_test()
            client = TestClient(app, base_url="http://127.0.0.1:18765")
            res = client.post("/api/auth/bootstrap", data={"code": code}, follow_redirects=False)
            self.assertEqual(res.status_code, 303)
            # 二次重放同一个引导码必须被拒绝
            self.assertEqual(client.post("/api/auth/bootstrap", data={"code": code}).status_code, 403)
            # 模拟 F5 刷新：仅凭 HttpOnly Cookie 即可连续读取
            self.assertEqual(client.get("/api/local/ping-auth").status_code, 200)
            self.assertEqual(client.get("/api/local/ping-auth").status_code, 200)
            # CSRF 防护：携带有效 Cookie 但缺少 X-NM-Requested-With 或 Origin 错误必须 403
            self.assertEqual(client.post("/api/local/mutate").status_code, 403)
            self.assertEqual(
                client.post("/api/local/mutate", headers={"X-NM-Requested-With": "1", "Origin": "http://evil.com"}).status_code,
                403,
            )
            # DNS Rebinding 防护：篡改 Host 头必须 403
            self.assertEqual(
                client.get("/api/local/ping-auth", headers={"Host": "evil.rebind.test:18765"}).status_code,
                403,
            )
            # 合法本机写请求通过
            ok_res = client.post(
                "/api/local/mutate",
                headers={"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:18765"},
            )
            self.assertEqual(ok_res.status_code, 200)

    def test_diag_manager_rejects_unsafe_host_and_enforces_concurrency_cap(self) -> None:
        # Review Focus #4: 拦截连字符参数注入并限制并发子进程数
        from app.web.diag_stream import LiveDiagManager

        mgr = LiveDiagManager(max_concurrent=2)
        with self.assertRaises(ValueError):
            mgr.start_task("ping", "-w 9999")
        with self.assertRaises(ValueError):
            mgr.start_task("traceroute", "127.0.0.1;whoami")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_local_auth_and_diag_stream -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.web.local_auth'`

- [ ] **Step 3: 实现 `app/web/local_auth.py` 与 `app/web/diag_stream.py`**

`issue_bootstrap_file` 在 Windows 上使用仅当前用户目录存储并在交换后立即删除 `bootstrap.html`；`LiveDiagManager` 在 Windows 使用 `ping -t` / `tracert -d`，在 Linux 使用 `ping` / `traceroute -n`（回退 `tracepath`），经 `spawn_clean` 启动并在 `finally` 块强制 `terminate()`。

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_local_auth_and_diag_stream -v`
Expected: PASS

```bash
git add app/web/local_auth.py app/web/diag_stream.py tests/test_local_auth_and_diag_stream.py
git commit -m "feat(security): add one-time local bootstrap auth, CSRF/Host guards, and bounded streaming diagnostics"
```

---

### Task 5: 本机管理全量 API 路由与 `DualWebServerManager` 双服务托管（阶段 2c）

**Files:**
- Create: `app/web/local_app.py`
- Create: `app/web/servers.py`
- Test: `tests/test_local_management_api.py`

**Interfaces:**
- Consumes: `MonitorRuntime`, `LocalAuthManager`, `LiveDiagManager`, `create_readonly_app`, `REDACTED_SETTING_KEYS`, `REDACTED_TARGET_KEYS`, `app/core/*`（`endpoint_locator`, `snmp_profiles`, `snmp_check`, `config_backup`, `ssh_credentials`, `ops_reports`, `assets`, `port_scan`）, `app/utils/*`（`config`, `autostart`, `shortcut`）
- Produces:
  - `MASK_PLACEHOLDER = "••••••••"`
  - `create_local_app(runtime: MonitorRuntime, auth: LocalAuthManager, diag: LiveDiagManager, on_show_window: Callable[[], None], static_dir: Path | None = None) -> FastAPI`：
    - 状态与推送：`GET /api/local/bootstrap-state`、`GET /api/local/events`（SSE：推送 `state_changed`, `inspection_progress`, `focus_window`, `heartbeat`）、`POST /api/local/show-window`（使用独立 `wakeup_token` 供二次双击唤醒）
    - 监控与巡检：`POST /api/local/monitor/pause`、`/resume`、`/check-now`、`/inspect-websites`
    - 目标管理：`GET/POST /api/local/targets`、`PUT/DELETE /api/local/targets/{target_key}`、`POST /api/local/targets/test-connection`、`POST /api/local/targets/batch-import`、`POST /api/local/targets/{target_key}/mute`、`GET /api/local/targets/{target_key}/detail`（含 `1h/6h/24h` 历史降采样曲线、状态跳变、SNMP 实时接口/DDM/磁盘/风扇电源）、`PATCH /api/local/targets/{target_key}/quick-meta`（更新 `snmp_critical_ports` 与运维备注）
    - 设置与系统：`GET/PUT /api/local/settings`（自动掩码脱敏与未改掩码原值保留；校验 C1 局域网无密码拒保存；联动 `set_autostart`）、`POST /api/local/system/create-shortcut`、`POST /api/local/system/launch-client`（`ssh` / `rdp` / `browser`，校验 `is_safe_host_argument` + `spawn_clean`）
    - 6 大工具与数据报表：`/api/local/tools/locator`、`/api/local/tools/oid-profiles`（含 `POST .../probe` 真机探测）、`/api/local/tools/config-backup/*`（SSH 凭据模板 CRUD、绑定、备份执行、Diff 快照、`POST .../forget-host-key`）、`/api/local/tools/baseline/*`、`/api/local/tools/snmp-discover`、`/api/local/tools/port-test`、`/api/local/tools/diag/*`（流式 Ping/Tracert 启动、SSE 输出、停止）、`/api/local/data/*`（导出历史 CSV、今日巡检 CSV、资产台账 UTF-8 BOM CSV、故障归档复盘与 HTML 月报、配置包 ZIP 完整/脱敏下载与 `<= 20 MB` 上传恢复）
  - `DualWebServerManager(runtime: MonitorRuntime, on_show_window: Callable[[], None], logger: logging.Logger)`:
    - `start_local() -> int`（绑定 `127.0.0.1:0` 获取空闲端口并后台启动本机 uvicorn，写出 `0600` `runtime.json`）
    - `apply_lan_settings(settings: dict[str, Any]) -> tuple[bool, str]`（仅热重启局域网只读 uvicorn，不影响本机端口与 SSE）
    - `stop_all() -> None`

- [ ] **Step 1: 编写失败测试 `tests/test_local_management_api.py`**

```python
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient


class LocalManagementApiTests(unittest.TestCase):
    def test_masked_secrets_are_preserved_when_unchanged_and_updated_when_edited(self) -> None:
        # Review Focus #1: 回传掩码占位符不得覆盖磁盘真实密钥
        from app.web.local_app import MASK_PLACEHOLDER, merge_masked_secrets

        existing = {"wechat_webhook": "https://qyapi.weixin.qq.com/real-key", "dingtalk_secret": "real-sec", "ping_count": 1}
        incoming = {"wechat_webhook": MASK_PLACEHOLDER, "dingtalk_secret": "new-sec", "ping_count": 3}
        merged = merge_masked_secrets(existing, incoming, ("wechat_webhook", "dingtalk_secret"))
        self.assertEqual(merged["wechat_webhook"], "https://qyapi.weixin.qq.com/real-key")
        self.assertEqual(merged["dingtalk_secret"], "new-sec")
        self.assertEqual(merged["ping_count"], 3)

    def test_dual_servers_isolate_local_admin_from_lan_and_reject_passwordless_lan(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager
        from app.web.diag_stream import LiveDiagManager
        import queue

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            settings = {**DEFAULT_SETTINGS, "wechat_webhook": "https://secret-hook"}
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[]),
                alert_engine=mock.Mock(settings=settings), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=settings, tray=None,
            )
            auth = LocalAuthManager(expected_port=19000)
            app = create_local_app(rt, auth, LiveDiagManager(), on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            code = auth._peek_latest_code_for_test()
            client = TestClient(app, base_url="http://127.0.0.1:19000")
            client.post("/api/auth/bootstrap", data={"code": code})
            headers = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19000"}

            # 读取设置应返回掩码而非明文
            got = client.get("/api/local/settings").json()
            self.assertNotEqual(got["wechat_webhook"], "https://secret-hook")
            # 试图保存 0.0.0.0 无密码局域网大屏必须返回 400
            bad = client.put("/api/local/settings", json={**got, "web_dashboard_enabled": True, "web_dashboard_host": "0.0.0.0", "web_dashboard_password": ""}, headers=headers)
            self.assertEqual(bad.status_code, 400)
            # 添加并更新目标关键端口
            created = client.post("/api/local/targets", json={"name": "SW1", "address": "10.0.0.1", "check_type": "snmp"}, headers=headers)
            self.assertEqual(created.status_code, 200)
            self.assertEqual(len(rt.get_state_snapshot()["targets"]), 1)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_local_management_api -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.web.local_app'`

- [ ] **Step 3: 实现 `app/web/local_app.py` 与 `app/web/servers.py`**

所有调用 `MonitorDatabase`、SNMP、SSH、终端定位、端口扫描的路由一律定义为同步 `def` 路由函数（由 Starlette 工作线程池执行）；仅 SSE `/api/local/events` 与流式诊断 `/api/local/tools/diag/{task_id}/stream` 使用 `async def` + `StreamingResponse`（`text/event-stream`）。

- [ ] **Step 4: 运行全量后端测试确认阶段 2 里程碑绿灯**

Run: `python scripts/run_all_checks.py --no-smoke`
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add app/web/local_app.py app/web/servers.py tests/test_local_management_api.py
git commit -m "feat(web): implement local management FastAPI endpoints and DualWebServerManager"
```

---

### Task 6: 独立桌面窗口壳层、二次启动唤醒与浏览器 `--app=` 自动退路（阶段 3a）

**Files:**
- Create: `app/desktop_shell.py`
- Modify: [app/utils/autostart.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/utils/autostart.py#L19-L33)
- Test: `tests/test_desktop_shell.py`

**Interfaces:**
- Consumes: `app.utils.proc_env.spawn_clean`
- Produces:
  - `parse_launch_args(argv)` 扩展支持：`autostart`, `ui_window` (`--ui-window`), `browser_mode` (`--browser`), `classic` (`--classic`)
  - `write_runtime_discovery(runtime_dir: Path, port: int, wakeup_token: str) -> Path` & `notify_existing_instance_to_show(runtime_dir: Path) -> bool`
  - `WindowSupervisor(runtime_dir: Path, get_bootstrap_file: Callable[[], Path], emit_focus_event: Callable[[], None], logger: logging.Logger, force_browser: bool = False)`:
    - `open_or_focus() -> None`（若窗口子进程存活则调用 `emit_focus_event()`，否则写出一次性 `bootstrap.html` 并拉起 `--ui-window` 子进程；若子进程退出码指示缺少 WebView2/WebKitGTK，自动探测 Edge / Chromium / 奇安信浏览器 / Firefox / `webbrowser` 以 `--app=` 打开）
    - `close() -> None`
  - `run_ui_window_subprocess(argv: Sequence[str]) -> int`（**零核心监控模块导入**：仅导入 `webview` 打开本地 `bootstrap.html`，并在后台轻量线程监听本地 SSE `focus_window` 事件，收到后在窗口处理上下文中执行 `window.restore(); window.show()`；若缺少 `webview` 或 GTK/WebView2 初始化失败返回专用退出码 `42` 触发浏览器退路）

- [ ] **Step 1: 编写失败测试 `tests/test_desktop_shell.py`**

```python
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class DesktopShellTests(unittest.TestCase):
    def test_parse_launch_args_supports_new_flags(self) -> None:
        from app.utils.autostart import parse_launch_args

        flags = parse_launch_args(["--autostart", "--browser", "--classic", "--ui-window"])
        self.assertTrue(flags["autostart"])
        self.assertTrue(flags["browser_mode"])
        self.assertTrue(flags["classic"])
        self.assertTrue(flags["ui_window"])

    def test_supervisor_focuses_running_child_or_falls_back_to_browser_app_mode(self) -> None:
        from app.desktop_shell import EXIT_WEBVIEW_UNAVAILABLE, WindowSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("<html></html>", encoding="utf-8")
            focused = []
            sup = WindowSupervisor(Path(tmp), lambda: boot, lambda: focused.append(True), mock.Mock())
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None
            sup._proc = fake_proc
            sup.open_or_focus()
            self.assertEqual(len(focused), 1)

            # 模拟麒麟无 WebKitGTK 子进程返回 EXIT_WEBVIEW_UNAVAILABLE (42)，自动回退浏览器 --app=
            dead_proc = mock.Mock()
            dead_proc.poll.return_value = EXIT_WEBVIEW_UNAVAILABLE
            with mock.patch("app.desktop_shell.spawn_clean", return_value=dead_proc), \
                    mock.patch("app.desktop_shell.open_in_system_browser_app") as browser_mock:
                sup._proc = None
                sup.open_or_focus()
                sup.handle_child_exit_if_needed()
                browser_mock.assert_called_once()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_desktop_shell -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.desktop_shell'`

- [ ] **Step 3: 实现 `app/desktop_shell.py` 并扩展 `parse_launch_args`**

在 `requirements.txt` 增加 `pywebview>=5.1,<6.0`（可选导入保护，确保无 GUI 依赖的测试容器即使未装 GTK 也能通过自动降级运行）。实现跨平台系统浏览器探测列表（Windows: `msedge`, `chrome`；Linux/麒麟: `qianxin-browser`, `qaxbrowser-safe`, `chromium`, `chromium-browser`, `google-chrome`, `firefox`）。

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_desktop_shell tests.test_single_instance_lock -v`
Expected: PASS

```bash
git add requirements.txt app/desktop_shell.py app/utils/autostart.py tests/test_desktop_shell.py
git commit -m "feat(shell): add isolated pywebview window subprocess, second-launch wakeup, and browser --app fallback"
```

---

### Task 7: 前端工程初始化、苹果风格设计令牌、基础控件库与实时 Store（阶段 3b）

**Files:**
- Create: `frontend/package.json`
- Create: `frontend/tsconfig.json`
- Create: `frontend/vite.config.ts`
- Create: `frontend/index.html`
- Create: `frontend/src/styles/tokens.css`
- Create: `frontend/src/api/client.ts`
- Create: `frontend/src/stores/monitor.ts`
- Create: `frontend/src/components/ui/NmButton.vue`
- Create: `frontend/src/components/ui/NmSwitch.vue`
- Create: `frontend/src/components/ui/NmSegmented.vue`
- Create: `frontend/src/components/ui/NmStatusBadge.vue`
- Create: `frontend/src/components/ui/NmSheet.vue`
- Create: `frontend/src/components/ui/NmSettingsGroup.vue`
- Create: `frontend/src/components/ui/NmToast.vue`
- Test: `frontend/src/__tests__/design_system_and_store.spec.ts`

**Interfaces:**
- Consumes: `/api/local/*` 与 `/api/*`（只读模式）、视觉画板 [2026-12-04-web-ui-prototype.html](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/docs/superpowers/specs/2026-12-04-web-ui-prototype.html)
- Produces:
  - `vite build` 静态产物输出至 `app/web_static/`（纯相对资源路径，零外部字体/脚本请求）
  - `tokens.css`: 完整实现 Spec 7.2~7.4 色彩（浅色 `#F5F5F7`/`#FFFFFF`/`#0066CC`/`#D70015`，深曜石大屏 `#090B10`/`#131620`/`#2997FF`/`#FF453A`、`@supports (backdrop-filter: blur(20px))` 渐进增强与 `#EFEFF4` 降级）、`14px` 正文字号、`.num` 等宽数字栈、`prefers-reduced-motion` 降级
  - `NmStatusBadge`: 严格绑定形状与颜色（`down` 实心红方块 `■`、`warn` 琥珀三角 `▲`、`suppressed` 紫色方块、`up` `7px` 绿圆点 `●` 且文字不染绿、`unknown` 空心灰圆 `○`）
  - `NmSheet`: `< 1536px` 浮层遮罩滑出（`200ms cubic-bezier(0.2, 0, 0, 1)`，`Esc`/遮罩关闭）
  - `useMonitorStore()`: 统一管理只读/本机模式识别、SSE 实时连接、断连自动切换 5s 轮询与横幅状态、超过 3 个周期数据过期检测、以及活动告警时的 `document.title` 闪烁。

- [ ] **Step 1: 初始化 `frontend/` 工程配置并安装依赖（Vue 3, Pinia, Reka UI, ECharts, Lucide Vue Next, Vitest, `@vue/test-utils`, jsdom）**

Run (outside sandbox if npm registry access is needed): `npm --prefix frontend install`
Expected: `frontend/package-lock.json` 生成且无高危漏洞

- [ ] **Step 2: 编写前端失败单测 `frontend/src/__tests__/design_system_and_store.spec.ts`**

断言：① `NmStatusBadge` 对 5 种状态分别渲染对应的几何形状类名与无障碍文本；② `apiClient` 对所有 `POST/PUT/PATCH/DELETE` 自动附加 `X-NM-Requested-With: 1`；③ `useMonitorStore` 在 SSE `onerror` 触发时自动将 `connectionLost` 置为 `true` 并启动 5000ms 轮询定时器。

- [ ] **Step 3: 运行 Vitest 确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 4: 实现 `tokens.css`、7 个苹果风格基础 UI 组件、`api/client.ts` 与 `stores/monitor.ts`**

严格复刻 [2026-12-04-web-ui-prototype.html](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/docs/superpowers/specs/2026-12-04-web-ui-prototype.html) 的 CSS 变量、圆角（`8px/12px/14px`）、毛玻璃侧栏和组件交互。

- [ ] **Step 5: 运行前端单测、类型检查与静态构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS，`app/web_static/index.html` 生成且不含任何 `http://` / `https://` 外部资源引用

```bash
git add frontend/ .gitignore
git commit -m "feat(frontend): scaffold Vue 3 + Reka UI Apple-style design system and SSE/polling store"
```

---

### Task 8: 工作台外框、概览页、目标列表页与右侧设备详情/编辑抽屉（阶段 4a）

**Files:**
- Create: `frontend/src/components/layout/SidebarNav.vue`
- Create: `frontend/src/components/layout/SentinelTopbar.vue`
- Create: `frontend/src/components/layout/StateBanner.vue`
- Create: `frontend/src/views/OverviewView.vue`
- Create: `frontend/src/views/TargetsView.vue`
- Create: `frontend/src/components/targets/TargetDetailSheet.vue`
- Create: `frontend/src/components/targets/TargetEditSheet.vue`
- Create: `frontend/src/components/charts/MetricTrendChart.vue`
- Modify: `frontend/src/App.vue`
- Test: `frontend/src/__tests__/targets_and_detail.spec.ts`

**Interfaces:**
- Consumes: `useMonitorStore()`, `apiClient`, ECharts 按需折线图模块 (`LineChart`, `GridComponent`, `TooltipComponent`)
- Produces:
  - 完整工作台壳层（毛玻璃侧栏 + 顶栏哨位条：故障汇总、今日网页巡检胶囊进度、更新时间、告警音开关、监控运行开关、立即检测 + 7.6 节暂停/断连/过期横幅）
  - `OverviewView`: 核心统计、待处理异常与根因抑制跳转、今日网页巡检卡片（一键开始/重测失败项）、TLS 证书与资产维保临期提醒卡片、24h 稳定性列表
  - `TargetsView`: 分段筛选（全部 / 仅看异常 / 网络与安全 / 服务器 / 网页与业务）、实时搜索、分组筛选、标准 `40px` / 紧凑 `31px` 行高切换、正常行无底色而故障行红底置顶、行右键菜单与 `⋯` 快捷操作、空状态三入口引导
  - `TargetDetailSheet`: `1h/6h/24h` **延迟/CPU/内存/温度**四指标曲线、交换机端口面板矩阵与**点击切换 `★` 关键端口（`snmp_critical_ports`）**、实时带宽/错包/光模块 DDM/磁盘水位/风扇电源状态、内嵌 **SSE 实时持续 Ping / 路由追踪流式终端（含停止按钮）**、状态跳变时间线与运维备注自动保存
  - `TargetEditSheet`: 新建/编辑目标全字段表单（含资产台账四字段、上游依赖下拉、SNMP v1/v2c/v3、HTTP 关键字/TLS 开关）及 **“保存前测试连接”** 按钮。

- [ ] **Step 1: 编写失败组件测试 `frontend/src/__tests__/targets_and_detail.spec.ts`**

测试验证：① 空目标列表渲染“添加目标 / SNMP 发现 / 批量导入”三入口；② 正常目标行不带 `.row-down` 彩色类，故障目标行带 `.row-down` 且排序置顶；③ 在 `TargetDetailSheet` 中点击交换机端口格子会调用 `PATCH /api/local/targets/{key}/quick-meta` 更新 `snmp_critical_ports`；④ 局域网只读模式下自动隐藏编辑、SSH、RDP 等本机管理按钮。

- [ ] **Step 2: 运行测试确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 3: 实现壳层、概览页、目标页、详情抽屉与编辑抽屉**

严格遵循每页最多 1 个强调色主按钮（目标页仅 `+ 添加目标` 为蓝色实底），所有数字与 IP 列应用 `.num` 等宽样式。

- [ ] **Step 4: 运行测试与构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS

```bash
git add frontend/src/
git commit -m "feat(frontend): implement workbench shell, overview, targets table, and slide-out detail/edit sheets"
```

---

### Task 9: 沉浸式 `#090B10` 深色监控大屏与交互式网络拓扑页（阶段 4b）

**Files:**
- Create: `frontend/src/views/NocWallView.vue`
- Create: `frontend/src/views/TopologyView.vue`
- Create: `frontend/src/components/topology/LldpDiscoverySheet.vue`
- Test: `frontend/src/__tests__/noc_wall_and_topology.spec.ts`

**Interfaces:**
- Consumes: `useMonitorStore()`, ECharts (`GraphChart`, `PieChart`), `/api/topology`, `/api/local/tools/lldp-discover`
- Produces:
  - `NocWallView`: 进入时自动隐藏浅色侧栏与普通顶栏，铺满 `#090B10` 深曜石画布；包含顶部态势栏（时钟、分页轮播指示、暂停/断连琥珀色横幅、`返回工作台 (Esc)`）、5 枚态势指标卡 + 可用率环图、3×3 节点态势卡片（含 CPU/内存/端口占比细条，12 秒自动翻页轮播开关）、活动故障与根因抑制队列、24 小时稳定性热力矩阵；支持 `F11` 全屏与局域网只读模式直达。
  - `TopologyView` & `LldpDiscoverySheet`: 基于 `parent` 依赖自动分层渲染节点与连线（故障红、受上游影响紫、慢响应橙、正常灰绿），支持鼠标拖拽节点防抖保存 `topology_layout.json`、画布缩放平移、一键自动重排、点击节点滑出 `TargetDetailSheet`，以及本机模式下扫描 SNMP `lldpRemTable` 勾选确认写入上游依赖。

- [ ] **Step 1: 编写失败测试 `frontend/src/__tests__/noc_wall_and_topology.spec.ts`**

验证：① 进入 `NocWallView` 时外层侧栏隐藏，暂停状态下大屏顶部渲染暂停提示横幅，12 秒轮播定时器可开关，按 `Escape` 退回工作台（只读模式下隐藏“返回工作台”管理入口）；② `TopologyView` 拖拽节点后触发拓扑坐标保存请求。

- [ ] **Step 2: 运行测试确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 3: 实现 `NocWallView.vue`、`TopologyView.vue` 与 `LldpDiscoverySheet.vue`**

- [ ] **Step 4: 运行测试与构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS

```bash
git add frontend/src/
git commit -m "feat(frontend): add immersive #090B10 NOC monitoring wall and interactive ECharts topology view"
```

---

### Task 10: 苹果风分组设置页、6 大排障工具滑出面板与数据报表页（阶段 4c）

**Files:**
- Create: `frontend/src/views/SettingsView.vue`
- Create: `frontend/src/views/ToolsView.vue`
- Create: `frontend/src/components/tools/EndpointLocatorSheet.vue`
- Create: `frontend/src/components/tools/OidProfileSheet.vue`
- Create: `frontend/src/components/tools/ConfigBackupDiffSheet.vue`
- Create: `frontend/src/components/tools/BaselineCompareSheet.vue`
- Create: `frontend/src/components/tools/SnmpDiscoverySheet.vue`
- Create: `frontend/src/components/tools/NetworkDiagSheet.vue`
- Create: `frontend/src/views/DataReportsView.vue`
- Test: `frontend/src/__tests__/settings_tools_reports.spec.ts`

**Interfaces:**
- Consumes: `/api/local/settings`, `/api/local/system/*`, `/api/local/tools/*`, `/api/local/data/*`
- Produces:
  - `SettingsView`: 左侧 5 分区（通知渠道与测试发送、告警与抑制策略、检测参数、局域网大屏与系统启动、关于网哨）+ 右侧圆角白色分组列表（含 `startup_view` 默认启动视图、开机自启开关、创建桌面快捷方式、打开局域网大屏、C1 非回环无密码前端即时校验）
  - `ToolsView`: 6 张工具卡片，点击从右侧滑出宽幅 `NmSheet`：
    1. IP / MAC 终端定位（ARP + MAC 转发表扫描结果表格）
    2. 自定义 SNMP OID 模板（内置 14 套厂商参考抽屉 + 自定义编辑 + **在线真机 OID 探测测试**）
    3. 交换机配置备份与 Diff（设备绑定、手动批量备份、**双栏/行内彩色 Diff 视图**、**加密只读 SSH 凭据模板增删改**、**SSH 主机密钥首次信任提示与变更重置**）
    4. 变更割接基线快照对比（拍基线 + 对比新增异常与端口回退）
    5. 网段 SNMP 自动发现（并发扫描 + 勾选一键导入纳管）
    6. Ping / 路由追踪 / 批量端口测试工作台
  - `DataReportsView`: 近 7/30 天故障事件归档与复盘结论编辑、一键导出 HTML 运维月报、导出检测历史/今日巡检/资产台账 UTF-8 BOM CSV、配置包 ZIP 完整备份/脱敏导出与文件上传恢复。

- [ ] **Step 1: 编写失败测试 `frontend/src/__tests__/settings_tools_reports.spec.ts`**

验证：① `SettingsView` 在开启局域网大屏且地址为 `0.0.0.0`、密码为空时阻止提交并显示中文错误提示；② `ToolsView` 点击 6 张卡片均可滑出对应工具抽屉；③ `ConfigBackupDiffSheet` 正确渲染 `+`/`-` 彩色配置变更行与“重置主机密钥信任”操作。

- [ ] **Step 2: 运行测试确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 3: 实现 `SettingsView`、`ToolsView`（含 6 个工具面板）与 `DataReportsView`**

- [ ] **Step 4: 运行前端全量检查与构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS（Spec 第 6 节功能清单与第 7.6 节状态 100% 覆盖）

```bash
git add frontend/src/
git commit -m "feat(frontend): complete grouped settings, 6 troubleshooting tool sheets, and data/report center"
```

---

### Task 11: 默认入口切换、`onedir`/便携双打包、双安装包与 CI / 自检脚本升级（阶段 5）

**Files:**
- Modify: [app/main.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/main.py)
- Modify: [build.spec](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/build.spec)
- Create: `build_portable.spec`
- Modify: [installer/NetworkMonitor.iss](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/installer/NetworkMonitor.iss)
- Modify: [scripts/build_kylin.sh](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/scripts/build_kylin.sh)
- Modify: [.github/workflows/release.yml](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/.github/workflows/release.yml)
- Modify: [scripts/run_all_checks.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/scripts/run_all_checks.py)
- Modify: [ROADMAP.md](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/ROADMAP.md)
- Test: `tests/test_entrypoint_and_packaging_specs.py`

**Interfaces:**
- Consumes: `MonitorRuntime`, `DualWebServerManager`, `WindowSupervisor`, `run_ui_window_subprocess`, `notify_existing_instance_to_show`
- Produces:
  - `app/main.py`:
    1. 顶部第一行检查 `--ui-window`，立即委托 `run_ui_window_subprocess` 并退出；
    2. `SingleInstanceGuard.acquire()` 失败时调用 `notify_existing_instance_to_show()` 唤醒已有窗口并退出（仅当传入 `--classic` 时才走旧分支）；
    3. 默认启动 `MonitorRuntime` + `DualWebServerManager` + `TrayIcon`；非 `--autostart` 时通过 `WindowSupervisor` 打开窗口（支持 `startup_view == "wall"` 直接打开 `/#/wall`）；传入 `--classic` 时仍启动旧 `MainWindow`（保留一个版本过渡）。
  - `build.spec`（`COLLECT` `onedir` 目录模式，打包 `app/web_static`、`assets`、`pysnmp` 与 FastAPI/uvicorn/pywebview 隐藏导入）与 `build_portable.spec`（单文件便携版）。
  - `installer/NetworkMonitor.iss`: 支持打包 `dist\NetworkMonitor\*` 目录产物，并通过预处理宏 `#ifdef BundleWebView2` 同时支持编译“标准精简版”与“内网 WebView2 完整版”。
  - `scripts/build_kylin.sh` & `.github/workflows/release.yml`: 新增 `build-frontend` Node job；麒麟 `.deb` 部署 `onedir` 至 `/opt/network-monitor/`，并在 `DEBIAN/control` 中设置 `Depends: libc6, iputils-ping` 与 `Recommends: libwebkit2gtk-4.1-0 | libwebkit2gtk-4.0-37, gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0, pulseaudio-utils | alsa-utils`。
  - `scripts/run_all_checks.py`: 新增前端检查阶段（TypeScript + Vitest + Vite 构建），更新 `stage_smoke` 使用 `--autostart` 静默后台启动并同时校验本机服务引导/SSE 与只读接口三个自检目标全 `up`，新增可选 `--with-e2e`。

- [ ] **Step 1: 编写失败测试 `tests/test_entrypoint_and_packaging_specs.py`**

测试断言：① `app.main.run(["--ui-window", ...])` 在不触发 `SingleInstanceGuard.acquire()` 的前提下直接进入 `run_ui_window_subprocess`；② 二次启动抢锁失败时调用 `notify_existing_instance_to_show` 而不抛错；③ 校验 `scripts/build_kylin.sh` 与 `.github/workflows/release.yml` 中 `webkit2gtk` 位于 `Recommends:` 而非 `Depends:`，且 `ROADMAP.md` 已注明本次依赖策略调整。

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_entrypoint_and_packaging_specs -v`
Expected: FAIL

- [ ] **Step 3: 修改 `app/main.py`、打包脚本、Inno Setup、CI 工作流、`run_all_checks.py` 与 `ROADMAP.md`**

- [ ] **Step 4: 运行完整 `run_all_checks.py`（含真实进程端到端冒烟测试）**

Run: `python scripts/run_all_checks.py`
Expected: PASS（环境、编译、ruff、前端单测与构建、Python 全量单测、真实子进程端到端冒烟全部 `PASS`）

- [ ] **Step 5: 提交代码**

```bash
git add app/main.py build.spec build_portable.spec installer/NetworkMonitor.iss scripts/build_kylin.sh .github/workflows/release.yml scripts/run_all_checks.py ROADMAP.md tests/test_entrypoint_and_packaging_specs.py
git commit -m "feat(release): switch default UI to web desktop shell, add onedir/portable builds, and update CI/smoke checks"
```

---

### Task 12: 移除旧 Tkinter 界面代码与全部 `tkinter` 残留依赖（阶段 6，下一版本执行）

> [!IMPORTANT]
> 按 Spec 第 8 节与 11.8 节决定：若当前版本需保留 `--classic` 过渡一个发布周期，则在发布首个新界面稳定版并完成三平台验收后，再执行本 Task 完成彻底清理；若维护者决定直接一步到位也在本 Task 收口。

**Files:**
- Delete: `app/gui/`（全部旧 Tkinter 窗口、弹窗与 `theme.py`；托盘与目标模型已在 Task 1 迁入 `app/core/`）
- Modify: [app/main.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/main.py)
- Modify: [app/utils/shortcut.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/app/utils/shortcut.py)
- Modify: [scripts/run_all_checks.py](file:///C:/Users/%E6%B5%B7%E6%98%9F/.gemini/antigravity/scratch/NetworkMonitor/scripts/run_all_checks.py)
- Modify / Delete: 清理或迁移 `tests/` 下仅针对旧 Tkinter 组件的测试（`tests/test_ui_workbench.py`, `tests/test_monitor_wall.py`, `tests/test_gui_background.py`, 以及 `tests/test_web_dashboard_exposure.py` 中的 `SettingsDialogValidationTests`——该校验已由 Task 5 的 FastAPI 设置校验与 Task 10 的 Vitest 测试替代）
- Test: `tests/test_zero_tkinter_imports.py`

**Interfaces:**
- Consumes: Task 1–11 全部新架构接口
- Produces: 全仓 `app/`、`scripts/`、`tests/` 零 `tkinter` 依赖（无 `python3-tk` 的干净 Linux 环境可直接运行）。

- [ ] **Step 1: 编写失败测试 `tests/test_zero_tkinter_imports.py`**

```python
import ast
import unittest
from pathlib import Path


class ZeroTkinterTests(unittest.TestCase):
    def test_no_python_file_imports_tkinter_or_app_gui(self) -> None:
        root = Path(__file__).resolve().parents[1]
        offenders: list[str] = []
        for folder in ("app", "scripts", "tests"):
            for py_file in (root / folder).rglob("*.py"):
                if py_file.name == "test_zero_tkinter_imports.py":
                    continue
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == "tkinter" or alias.name.startswith(("tkinter.", "app.gui")):
                                offenders.append(f"{py_file.relative_to(root)}:{node.lineno}")
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        if node.module == "tkinter" or node.module.startswith(("tkinter.", "app.gui")):
                            offenders.append(f"{py_file.relative_to(root)}:{node.lineno}")
        self.assertEqual(offenders, [], f"残留 tkinter/app.gui 引用: {offenders}")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_zero_tkinter_imports -v`
Expected: FAIL（列出 `app/gui/*`、`app/main.py`、`app/utils/shortcut.py`、`scripts/run_all_checks.py` 等文件）

- [ ] **Step 3: 删除 `app/gui/`、移除 `--classic` 分支、清理 `app/utils/shortcut.py` / `scripts/run_all_checks.py` / `.github/workflows/release.yml` 中的 `tkinter` 与 `python3-tk` 强依赖**

- [ ] **Step 4: 运行全量自检与打包检查验证零回归**

Run: `python scripts/run_all_checks.py --with-build`
Expected: PASS（全部阶段与 PyInstaller 打包 100% 通过）

- [ ] **Step 5: 提交代码**

```bash
git add -A
git commit -m "chore(cleanup): remove legacy Tkinter GUI and all python3-tk dependencies"
```
