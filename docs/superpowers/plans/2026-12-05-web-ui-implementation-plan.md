# 网哨（NetworkMonitor）苹果风格 Web 桌面界面改造实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将网哨桌面工作台、监控大屏与局域网只读大屏统一重构为基于 FastAPI 双实例后台 + Vue 3 苹果风格前端 + 独立桌面窗口子进程的离线跨平台系统，完整保留现有全部运维功能并在最后阶段安全移除旧 Tkinter 界面。

**Architecture:** 后台常驻守护进程通过 `MonitorRuntime`（`RLock` + Copy-on-Write 快照）集中持有监控状态、配置与本机声光告警，并同时驱动两个物理隔离的 uvicorn 服务：始终仅监听 `127.0.0.1` 随机端口的本机管理服务（经 `0600` 本地一次性引导页 POST 换取 `HttpOnly; SameSite=Strict` 会话并由同源脚本跳回 `/`，写接口强制三重校验）与按需启用的局域网只读服务（仅挂载 4 个脱敏只读接口）。桌面窗口通过极速分流的 `--ui-window` 子进程运行 `pywebview`（凭 `wakeup_token` 订阅专用窗口前置流，缺失运行时自动降级系统浏览器 `--app=` 模式），并在进入大规模前端页面开发前先行完成麒麟与 Windows 双端最小打包实机门禁验证。

**Architecture Diagram:**

```mermaid
flowchart TD
    subgraph Daemon["网哨后台守护进程 (常驻)"]
        ME["MonitorEngine (探测线程池 + pause/resume + 恢复补备份)"]
        RT["MonitorRuntime (RLock 状态快照 / 声光告警 / 事件广播)"]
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
        BOOT["0600 bootstrap.html POST -> 200 同源脚本跳转"]
        WV["pywebview (WebView2 / WebKitGTK) 或系统浏览器 --app="]
        FOCUS["wakeup_token 订阅 /api/local/window-events 自置顶"]
        VUE["Vue 3 + Reka UI + ECharts (app/web_static/)"]
        BOOT --> WV --> VUE
        FOCUS --> WV
    end

    LAN_CLIENT["局域网浏览器 / 大屏机"]

    VUE <-->|"HTTP + SSE (127.0.0.1)"| LOCAL_API
    LAN_CLIENT -->|"PIN 登录 + 只读轮询"| LAN_API
```

**Tech Stack:** Python 3.10+（推荐 3.13）、FastAPI、uvicorn、anyio、python-multipart、pywebview、pystray、PyInstaller（安装版 `onedir` + 便携版 `onefile`）、httpx（仅开发测试 `requirements-dev.txt`）；Vue 3、TypeScript、Vite、Pinia、Reka UI、ECharts、Lucide Icons、Vitest。

**Spec:** [docs/superpowers/specs/2026-12-04-web-ui-design.md](../specs/2026-12-04-web-ui-design.md) & 视觉画板基线 [docs/superpowers/specs/2026-12-04-web-ui-prototype.html](../specs/2026-12-04-web-ui-prototype.html)

## Global Constraints

- **100% 纯内网离线与零外链**：前端构建产物统一输出至 `app/web_static/`，脚本、样式、Lucide 图标、ECharts 按需模块与内置 `.wav` 提示音全部本地打包；严禁请求任何外网资源。
- **跨平台、低 glibc 容器构建与安装零阻断**：支持 Windows 10/11 x64、银河麒麟 V10 `amd64` 与 `arm64`；Linux 包在低 glibc 多架构容器（默认 `manylinux_2_28`，或按目标机 `ldd --version` 实测基线配置）内构建并通过 `objdump -T` 符号门禁校验；麒麟 `.deb` 将 `webkit2gtk` 与音频工具放入 `Recommends` 而非 `Depends`。
- **宽松开源许可证**：项目为 Apache 2.0，新增运行与前端依赖必须为 MIT、BSD、Apache 2.0 或 ISC 许可；纯测试依赖放入 `requirements-dev.txt`。
- **配置与数据库 100% 向后兼容**：`config/*.json` 与 `data/monitor.db` 格式不变，从 v4.0.1 覆盖升级不丢配置、加密 SSH 凭据、备份归档与历史记录。
- **守护进程独立性与事件循环防阻塞**：关闭或刷新窗口绝不中断检测、定时任务与本机声光告警；所有同步 SQLite / SNMP / SSH 操作在 FastAPI 中必须走同步 `def` 路由线程池，严禁阻塞 asyncio/SSE 循环。
- **设计视觉与对比度红线**：对齐 [2026-12-04-web-ui-prototype.html](../specs/2026-12-04-web-ui-prototype.html)——浅色工作台 `#F5F5F7`、深曜石大屏 `#090B10`、正文 `14px` / **最小字号 `12px`** + 等宽数字 `tabular-nums`、弱装饰色 `#8E8E93`/`#636366` 严禁用于正文或状态文字、正常状态不铺行底色不上绿字、暂停与断连状态界面整体降饱和度置灰。

## Review Focus

1. **脱敏掩码回传覆盖真实密钥**：前端读取已配置的 Webhook / SNMP Community & v3 Key / 局域网密码时收到掩码占位符，若用户未修改该字段直接保存，后端必须保留原密钥而非把掩码落盘（由 Task 7 测试覆盖）。
2. **Linux PyInstaller `LD_LIBRARY_PATH` 污染外部程序**：冻结态启动系统浏览器、WebKit 子进程、SSH 终端、`ping` 或 `paplay` 时，必须还原 `LD_LIBRARY_PATH_ORIG`（由 Task 2 测试与 Task 10 真机门禁覆盖）。
3. **本机引导跨站 `SameSite=Strict` 首跳丢失及写接口 CSRF / DNS 重绑定**：`file://` 提交至 `/api/auth/bootstrap`（`Origin: null`）必须返回 `200 OK` 同源脚本跳转而非 `303 Redirect`；所有 `/api/local/*` 写接口必须同时校验 `client.host == "127.0.0.1"`、`Host == 127.0.0.1:<port>`、会话 Cookie、`X-NM-Requested-With: 1` 与 `Origin`（由 Task 5 测试覆盖，测试显式传入 `client=("127.0.0.1", 50000)`）。
4. **流式诊断参数注入与断连孤儿进程**：持续 Ping / 路由追踪传入 `-w` 等连字符开头伪参数或非法主机名必须返回 `400`，且客户端断连或超出 2 个并发上限时立即终止子进程（由 Task 5 测试覆盖）。
5. **暂停监控期间跳过定时配置备份、同日恢复自动补做且日报注明暂停时段**：暂停期间跨过备份时间点不得执行 SSH 备份且不置当日已备份标记，同日恢复后自动补做；跨过日报时间点照常发送并在正文注明暂停时段（由 Task 1 测试覆盖）。

---

### Task 1: 抽离无 Tk 目标模型/托盘并实现 `MonitorEngine` 暂停与恢复补备份（阶段 1a）

**Files:**
- Create: `app/core/target_schema.py`
- Create: `app/core/tray.py`
- Modify: [app/gui/config_dialog.py](../../../app/gui/config_dialog.py)
- Modify: [app/gui/tray.py](../../../app/gui/tray.py)
- Modify: [app/core/monitor.py](../../../app/core/monitor.py)
- Modify: [app/core/daily_report.py](../../../app/core/daily_report.py)
- Test: `tests/test_monitor_pause_and_schema.py`

**Interfaces:**
- Produces:
  - `app.core.target_schema`: `DEFAULT_GROUP: str`, `DEVICE_ROLE_LABELS: dict[str, str]`, `extract_host(address: str) -> str`, `normalize_target(raw: dict[str, Any]) -> dict[str, Any]`（零 `tkinter` 导入；`app/gui/config_dialog.py` 改为 re-export）。
  - `app.core.tray`: `TrayIcon(show_window, quit_app, logger, toggle_pause=None)`（`app/gui/tray.py` 改为 re-export）。
  - `build_daily_report(snapshot: dict[str, Any], first_failures: dict[str, str], settings: dict[str, Any], now: datetime | None = None, *, paused_note: str = "") -> str`。
  - `MonitorEngine.pause(now: datetime | None = None) -> None`, `MonitorEngine.resume(now: datetime | None = None) -> None`, `MonitorEngine.is_paused: bool`, `MonitorEngine.paused_at: datetime | None`, `MonitorEngine.paused_summary_for_date(day: date, now: datetime | None = None) -> str`。

- [ ] **Step 1: 编写失败单元测试 `tests/test_monitor_pause_and_schema.py`**

```python
import datetime as dt
import importlib
import queue
import sys
import unittest
from unittest import mock


class SchemaAndPauseTests(unittest.TestCase):
    def test_target_schema_has_no_tkinter_dependency(self) -> None:
        with mock.patch.dict(sys.modules, {"tkinter": None}):
            sys.modules.pop("app.core.target_schema", None)
            mod = importlib.import_module("app.core.target_schema")
            item = mod.normalize_target({"name": "核心交换机", "address": "10.0.0.1", "check_type": "ping"})
            self.assertEqual(item["group"], mod.DEFAULT_GROUP)
            self.assertEqual(mod.extract_host("https://10.0.0.2:8443/login"), "10.0.0.2")

    def test_pause_defers_config_backup_until_same_day_resume_and_sends_annotated_daily_report(self) -> None:
        # Review Focus #5: 对齐现有 _check_config_backup_due / _check_daily_report_due / build_daily_report 真实签名
        from app.core.monitor import MonitorEngine

        backup_cb = mock.Mock()
        notifier = mock.Mock()
        notifier.send_markdown.return_value = True
        settings = {
            "daily_report_enabled": True,
            "daily_report_time": "08:00",
            "config_backup_enabled": True,
            "config_backup_time": "02:30",
            "warranty_warn_days": 30,
        }
        alert_engine = mock.Mock(settings=settings, notifier=notifier)
        db = mock.Mock()
        db.get_app_state.return_value = None
        db.get_first_failures_today.return_value = {}
        db.get_dashboard_snapshot.return_value = {
            "status_counts": {"total": 1, "up": 1, "down": 0, "unknown": 0},
            "exceptions": [],
            "trends": [],
            "today_inspection": {"status": "not_started", "total": 0},
            "targets": [],
        }
        engine = MonitorEngine(
            [{"name": "GW", "address": "127.0.0.1", "check_type": "ping", "interval": 5, "enabled": True}],
            db, alert_engine, queue.Queue(), mock.Mock(), config_backup_callback=backup_cb,
        )
        # 替换定时备份线程为同步调用以便确定性断言
        engine._launch_scheduled_config_backup = lambda: (engine._run_scheduled_config_backup(), True)[1]  # type: ignore[method-assign]
        engine._executor.submit = lambda fn, *a, **kw: fn(*a, **kw)  # type: ignore[method-assign]

        engine.pause(now=dt.datetime(2026, 12, 5, 2, 0, 0))
        self.assertTrue(engine.is_paused)

        # 1) 暂停期间跨过 02:30：不执行备份，也不把当天标记为已备份
        engine._check_config_backup_due(now=dt.datetime(2026, 12, 5, 2, 35, 0))
        backup_cb.assert_not_called()

        # 2) 暂停期间跨过 08:00：引擎照常发出日报，且发出的 Markdown 正文注明暂停时段
        engine._check_daily_report_due(now=dt.datetime(2026, 12, 5, 8, 5, 0))
        notifier.send_markdown.assert_called_once()
        sent_md = notifier.send_markdown.call_args.args[0]
        self.assertIn("暂停", sent_md)
        self.assertIn("02:00", sent_md)

        # 3) 同日 09:00 恢复监控：自动补做当日定时交换机配置备份
        engine.resume(now=dt.datetime(2026, 12, 5, 9, 0, 0))
        self.assertFalse(engine.is_paused)
        engine._check_config_backup_due(now=dt.datetime(2026, 12, 5, 9, 1, 0))
        backup_cb.assert_called_once()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_monitor_pause_and_schema -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.core.target_schema'`

- [ ] **Step 3: 实现 `target_schema.py`、`tray.py`、`MonitorEngine` 暂停/恢复补备份与 `build_daily_report` `paused_note`**

在 `MonitorEngine._check_config_backup_due` 开头判断 `if self._paused: return`（不修改 `_last_backup_date` 与 `_backup_suppressed_today`，从而使同日 `resume()` 后下一次调度周期自然补做当日备份并写日志）；在 `_send_daily_report` 中将 `self.paused_summary_for_date(now.date(), now=now)` 传给 `build_daily_report(..., paused_note=...)`。

- [ ] **Step 4: 运行测试验证通过**

Run: `python -B -m unittest tests.test_monitor_pause_and_schema tests.test_daily_report_scheduler tests.test_core -v`
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add app/core/target_schema.py app/core/tray.py app/gui/config_dialog.py app/gui/tray.py app/core/monitor.py app/core/daily_report.py tests/test_monitor_pause_and_schema.py
git commit -m "feat(core): add pause/resume backup deferral to MonitorEngine and decouple target schema/tray"
```

---

### Task 2: Linux 动态库净化工具、内置提示音与纯无头 `MonitorRuntime`（阶段 1b）

**Files:**
- Create: `app/utils/proc_env.py`
- Create: `assets/alert_beep.wav`
- Create: `app/core/sound.py`
- Create: `app/core/runtime.py`
- Test: `tests/test_runtime_and_proc_env.py`

**Interfaces:**
- Consumes: `MonitorEngine`, `DesktopAlertPolicy`, `TrayIcon`, `ConfigManager`, `MonitorDatabase`
- Produces:
  - `app.utils.proc_env`: `clean_subprocess_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]`, `spawn_clean(args: Sequence[str], **kwargs) -> subprocess.Popen`（Linux 下还原 `LD_LIBRARY_PATH_ORIG` 并保留防御性 `close_fds=True`）
  - `app.core.sound`: `play_alert_beep(logger: logging.Logger) -> None`
  - `app.core.runtime.MonitorRuntime`:
    - `start_background() -> None`, `shutdown() -> None`
    - `get_state_snapshot() -> dict[str, Any]`（`RLock` + Copy-on-Write 返回 `targets`, `settings`, `topology_positions`, `monitoring_running`, `paused`, `paused_at`, `active_alerts`, `inspection_state`, `storage_errors`）
    - `save_targets_and_settings(targets: list[dict[str, Any]], settings: dict[str, Any]) -> None`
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

    def test_runtime_processes_events_delivers_alert_and_returns_isolated_snapshots(self) -> None:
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
                    # 验证返回的快照是隔离副本，外部篡改不影响内部状态
                    snap["targets"].clear()
                    self.assertEqual(len(rt.get_state_snapshot()["targets"]), 1)
                finally:
                    rt.unsubscribe_events(sub_id)
                    rt.shutdown()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_runtime_and_proc_env -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.utils.proc_env'`

- [ ] **Step 3: 实现 `proc_env.py`、`assets/alert_beep.wav`（`< 20 KB`）、`sound.py` 与 `MonitorRuntime`**

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_runtime_and_proc_env -v`
Expected: PASS

```bash
git add assets/alert_beep.wav app/utils/proc_env.py app/core/sound.py app/core/runtime.py tests/test_runtime_and_proc_env.py
git commit -m "feat(runtime): implement MonitorRuntime state owner, clean Linux subprocess env, and alert beep"
```

---

### Task 3: 将旧 Tkinter 工作台与旧局域网只读大屏平滑桥接至 `MonitorRuntime`（阶段 1c）

**Files:**
- Modify: [app/gui/main_window.py](../../../app/gui/main_window.py)
- Modify: [app/main.py](../../../app/main.py)
- Test: `tests/test_legacy_runtime_bridge.py`

**Interfaces:**
- Consumes: `MonitorRuntime`, `ReadOnlyWebDashboardServer`
- Produces:
  - `MainWindow` 从 `MonitorRuntime` 订阅事件并委托配置/拓扑坐标保存，不再在 GUI 线程自行维护声光告警状态机。
  - `app/main.py` 中的 `web_state_provider` 直接调用 `runtime.get_state_snapshot()` 为旧 `ReadOnlyWebDashboardServer` 提供实时 `targets`、`settings`、`topology_positions` 与 `monitoring_running`（安全移除 `WebStateHolder` 及 `publish_web_state_periodically`，保证在 Task 15 切换新入口前旧局域网大屏持续可用）。

- [ ] **Step 1: 编写失败测试 `tests/test_legacy_runtime_bridge.py`**

```python
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class LegacyRuntimeBridgeTests(unittest.TestCase):
    def test_legacy_web_server_reads_directly_from_runtime_without_web_state_holder(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.core.web_server import ReadOnlyWebDashboardServer
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        import urllib.request
        import json

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            targets = [{"name": "SW-Bridge", "address": "127.0.0.1", "check_type": "ping", "enabled": True}]
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=targets),
                alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=targets, settings=dict(DEFAULT_SETTINGS), tray=None,
            )
            server = ReadOnlyWebDashboardServer(get_state=rt.build_legacy_web_state, logger=mock.Mock())
            ok, _ = server.start("127.0.0.1", 0, "")
            self.addCleanup(server.stop)
            self.assertTrue(ok)
            url = f"http://127.0.0.1:{server.port}/api/targets"
            with urllib.request.urlopen(url, timeout=3) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(rows[0]["name"], "SW-Bridge")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_legacy_runtime_bridge -v`
Expected: FAIL with `AttributeError: 'MonitorRuntime' object has no attribute 'build_legacy_web_state'`

- [ ] **Step 3: 在 `MonitorRuntime` 增加 `build_legacy_web_state()` 并重构 `MainWindow` / `app/main.py` 接入 `MonitorRuntime`**

- [ ] **Step 4: 运行全量检查（含真实冒烟测试）验证阶段 1 完结绿灯**

Run: `python scripts/run_all_checks.py`
Expected: PASS（现有全部 `test_web_*`、`test_ui_workbench` 及端到端冒烟测试 100% 通过）

- [ ] **Step 5: 提交代码**

```bash
git add app/core/runtime.py app/gui/main_window.py app/main.py tests/test_legacy_runtime_bridge.py
git commit -m "refactor(gui): wire legacy MainWindow and ReadOnlyWebDashboardServer to MonitorRuntime"
```

---

### Task 4: 分离开发依赖并实现 FastAPI 局域网只读服务 `app/web/readonly_app.py`（阶段 2a）

**Files:**
- Modify: [requirements.txt](../../../requirements.txt)
- Create: `requirements-dev.txt`
- Create: `app/web/__init__.py`
- Create: `app/web/security_shared.py`
- Create: `app/web/readonly_app.py`
- Test: `tests/test_fastapi_readonly.py`

**Interfaces:**
- Consumes: `MonitorRuntime`, `MonitorDatabase`, `app.core.topology.build_topology_graph`, `app.core.ops_reports.build_ops_report_data`
- Produces:
  - `requirements.txt` 新增运行依赖：`fastapi>=0.115.0,<1.0.0`, `uvicorn>=0.30.0,<1.0.0`, `python-multipart>=0.0.9,<1.0.0`, `pywebview>=5.1,<6.0`；`requirements-dev.txt` 包含 `-r requirements.txt`, `httpx>=0.27.0,<1.0.0`, `ruff>=0.6.0`。
  - `app.web.security_shared`: `is_loopback_host`, `exposed_without_password_message`, `content_security_policy`, `PinSessionGuard`（5 次错误锁定 300 秒，`HttpOnly; SameSite=Lax` Cookie）, `sanitize_lan_targets`（严格白名单且剔除密钥与 `owner` 联系方式）。
  - `create_readonly_app(get_state: Callable[[], dict[str, Any]], password: str, static_dir: Path | None = None) -> FastAPI`：仅挂载 `/login`, `/logout`, `/api/health`, `/api/overview`, `/api/targets`, `/api/topology`, `/api/incidents` 与 `app/web_static/` 静态只读入口。

- [ ] **Step 1: 更新 `requirements.txt`、新建 `requirements-dev.txt` 并安装开发测试环境**

Run: `python -m pip install -r requirements-dev.txt`
Expected: 安装成功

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

    def test_lan_readonly_enforces_pin_lockout_strips_owner_and_exposes_no_write_routes(self) -> None:
        from app.web.readonly_app import create_readonly_app

        client = TestClient(create_readonly_app(self._state, password="2468"), client=("192.168.1.25", 51000))
        self.assertEqual(client.get("/api/targets").status_code, 401)
        for _ in range(5):
            client.post("/login", data={"password": "wrong"})
        self.assertEqual(client.post("/login", data={"password": "2468"}).status_code, 429)

        client2 = TestClient(create_readonly_app(self._state, password="2468"), client=("192.168.1.26", 51001))
        login_res = client2.post("/login", data={"password": "2468"}, follow_redirects=False)
        self.assertIn(login_res.status_code, (302, 303))
        self.assertIn("HttpOnly", login_res.headers.get("set-cookie", ""))
        rows = client2.get("/api/targets").json()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("snmp_community", rows[0])
        self.assertNotIn("owner", rows[0])
        self.assertIn(client2.post("/api/local/targets", json={"name": "x"}).status_code, (404, 405))
```

- [ ] **Step 3: 运行测试确认失败**

Run: `python -B -m unittest tests.test_fastapi_readonly -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.web'`

- [ ] **Step 4: 实现 `app/web/security_shared.py` 与 `app/web/readonly_app.py`**

- [ ] **Step 5: 运行测试并提交**

Run: `python -B -m unittest tests.test_fastapi_readonly tests.test_web_inspection tests.test_web_dashboard_exposure -v`
Expected: PASS

```bash
git add requirements.txt requirements-dev.txt app/web/__init__.py app/web/security_shared.py app/web/readonly_app.py tests/test_fastapi_readonly.py
git commit -m "feat(web): add FastAPI LAN read-only app and separate dev dependencies"
```

---

### Task 5: 本机同源跳转引导认证、三重写接口守卫与受限流式诊断管理器（阶段 2b）

**Files:**
- Create: `app/web/local_auth.py`
- Create: `app/web/diag_stream.py`
- Test: `tests/test_local_auth_and_diag_stream.py`

**Interfaces:**
- Consumes: `app.utils.netutil.is_safe_host_argument`, `app.utils.proc_env.spawn_clean`
- Produces:
  - `LocalAuthManager(expected_port: int)`:
    - `issue_bootstrap_file(runtime_dir: Path) -> Path`（写出 `0600` 权限 `bootstrap.html`，自动 `POST http://127.0.0.1:<port>/api/auth/bootstrap`）
    - `mount_bootstrap_routes(app: FastAPI)`：`POST /api/auth/bootstrap` 仅校验 `request.client.host == "127.0.0.1"`、`Host == f"127.0.0.1:{expected_port}"` 与单次 `bootstrap_code`（豁免 `Origin: null` 与 `X-NM-Requested-With`）；成功后设置 `HttpOnly; SameSite=Strict` Cookie 并返回 **`200 OK` 带 CSP nonce 的同源脚本 HTML `window.location.replace("/")`**（避免 `303 Redirect` 在真实浏览器中因跨站导航链丢失 `SameSite=Strict` Cookie）。
    - `verify_request(request: Request) -> None`（校验 `request.client.host == "127.0.0.1"`、`Host == f"127.0.0.1:{expected_port}"`、有效会话 Cookie；对 `POST/PUT/PATCH/DELETE` 额外强制校验 `X-NM-Requested-With == "1"` 且 `Origin == f"http://127.0.0.1:{expected_port}"`）。
    - `verify_wakeup_token(token: str) -> bool`（校验 `runtime.json` 专用窗口唤醒令牌）。
  - `LiveDiagManager(max_concurrent: int = 2)`:
    - `start_task(kind: Literal["ping", "traceroute"], host: str) -> str`
    - `stream_lines(task_id: str) -> AsyncIterator[str]`
    - `stop_task(task_id: str) -> bool`, `shutdown_all() -> None`

- [ ] **Step 1: 编写失败测试 `tests/test_local_auth_and_diag_stream.py`（显式传入 `client=("127.0.0.1", 50000)`）**

```python
import os
import sys
import tempfile
import unittest
from pathlib import Path
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient


class LocalAuthAndDiagTests(unittest.TestCase):
    def test_bootstrap_returns_same_origin_200_html_and_enforces_loopback_ip_csrf_and_host(self) -> None:
        # Review Focus #3: TestClient 显式传 client=("127.0.0.1", 50000)，并验证非回环 IP、Origin: null 首跳、CSRF 与 Host 重绑定
        from app.web.local_auth import LocalAuthManager

        auth = LocalAuthManager(expected_port=18765)
        app = FastAPI()
        auth.mount_bootstrap_routes(app)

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

            # 1) 非 127.0.0.1 来源必须直接 403
            lan_client = TestClient(app, base_url="http://127.0.0.1:18765", client=("192.168.1.50", 50000))
            self.assertEqual(lan_client.post("/api/auth/bootstrap", data={"code": code}).status_code, 403)

            # 2) 本机 file:// 提交（Origin: null）返回 200 同源跳转页而非 303，且单次作废
            local_client = TestClient(app, base_url="http://127.0.0.1:18765", client=("127.0.0.1", 50000))
            res = local_client.post("/api/auth/bootstrap", data={"code": code}, headers={"Origin": "null"})
            self.assertEqual(res.status_code, 200)
            self.assertIn('location.replace("/")', res.text)
            self.assertEqual(local_client.post("/api/auth/bootstrap", data={"code": code}).status_code, 403)

            # 3) F5 连续刷新保持会话有效
            self.assertEqual(local_client.get("/api/local/ping-auth").status_code, 200)
            self.assertEqual(local_client.get("/api/local/ping-auth").status_code, 200)

            # 4) 缺少自定义头、Origin 不符或 Host 重绑定一律 403
            self.assertEqual(local_client.post("/api/local/mutate").status_code, 403)
            self.assertEqual(
                local_client.post("/api/local/mutate", headers={"X-NM-Requested-With": "1", "Origin": "http://evil.com"}).status_code,
                403,
            )
            self.assertEqual(
                local_client.get("/api/local/ping-auth", headers={"Host": "evil.rebind.test:18765"}).status_code,
                403,
            )

            # 5) 合法本机写请求通过
            ok_res = local_client.post(
                "/api/local/mutate",
                headers={"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:18765"},
            )
            self.assertEqual(ok_res.status_code, 200)

    def test_diag_manager_rejects_unsafe_host_and_caps_concurrency(self) -> None:
        # Review Focus #4
        from app.web.diag_stream import LiveDiagManager

        mgr = LiveDiagManager(max_concurrent=2)
        for bad in ("-w 9999", "--help", "127.0.0.1;whoami", ""):
            with self.assertRaises(ValueError):
                mgr.start_task("ping", bad)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_local_auth_and_diag_stream -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.web.local_auth'`

- [ ] **Step 3: 实现 `app/web/local_auth.py` 与 `app/web/diag_stream.py`**

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_local_auth_and_diag_stream -v`
Expected: PASS

```bash
git add app/web/local_auth.py app/web/diag_stream.py tests/test_local_auth_and_diag_stream.py
git commit -m "feat(security): add same-origin bootstrap auth, loopback/CSRF/Host guards, and diag stream manager"
```

---

### Task 6: 本机状态流、窗口唤醒流、监控控制与目标管理全套接口（阶段 2c-1）

**Files:**
- Create: `app/web/routers/__init__.py`
- Create: `app/web/routers/targets.py`
- Create: `app/web/local_app.py`
- Test: `tests/test_local_targets_api.py`

**Interfaces:**
- Consumes: `MonitorRuntime`, `LocalAuthManager`, `app.core.target_schema`, `MonitorDatabase`
- Produces:
  - 状态与窗口控制路由：
    - `GET /api/local/bootstrap-state`（返回完整首屏状态、目标、概览、维保提醒 `collect_warranty_warnings`、活动告警）
    - `GET /api/local/events`（面向浏览器前端的 SSE：`state_changed`, `inspection_progress`, `heartbeat`）
    - `POST /api/local/show-window`（校验 `X-NM-Wakeup-Token`，触发打开或向窗口控制流广播 `focus_window`）
    - `GET /api/local/window-events`（校验 `127.0.0.1` + `X-NM-Wakeup-Token`，专供窗口子进程 Python 线程无 Cookie 订阅 `focus_window` / `shutdown_window`）
  - 监控与巡检控制路由：
    - `POST /api/local/monitor/pause`、`POST /api/local/monitor/resume`、`POST /api/local/monitor/check-now`、`POST /api/local/monitor/inspect-websites`（支持 `{"retry_only": true}` 重测失败项）
  - 目标管理全套路由（覆盖规范第 6 节目标页、右键菜单与详情抽屉全部操作）：
    - `GET /api/local/targets`、`POST /api/local/targets`、`PUT /api/local/targets/{target_key}`、`DELETE /api/local/targets/{target_key}`
    - `POST /api/local/targets/{target_key}/duplicate`（复制目标并自动生成不重名副本）
    - `POST /api/local/targets/test-connection`（保存前单次实时探测 Ping/TCP/HTTP/SNMP）
    - `POST /api/local/targets/batch-import`（文本/CSV 批量导入目标）
    - `POST /api/local/targets/{target_key}/mute`（支持静默 30 分钟、2 小时、取消静默及自定义**维护时段静默** `until_iso`）
    - `GET /api/local/targets/{target_key}/detail`（含 `1h/6h/24h` 延迟/CPU/内存/温度曲线、状态跳变时间线、SNMP 实时端口/DDM/磁盘分区/风扇电源）
    - `PATCH /api/local/targets/{target_key}/quick-meta`（更新 `snmp_critical_ports` 关键端口勾选与多行运维备注）

- [ ] **Step 1: 编写失败测试 `tests/test_local_targets_api.py`**

```python
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient


class LocalTargetsApiTests(unittest.TestCase):
    def test_target_crud_duplicate_maintenance_mute_and_critical_ports(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[]),
                alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=dict(DEFAULT_SETTINGS), tray=None,
            )
            auth = LocalAuthManager(expected_port=19100)
            app = create_local_app(rt, auth, on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            client = TestClient(app, base_url="http://127.0.0.1:19100", client=("127.0.0.1", 50000))
            client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
            hdrs = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19100"}

            # 新建目标
            r1 = client.post("/api/local/targets", json={"name": "接入SW", "address": "10.0.3.1", "check_type": "snmp"}, headers=hdrs)
            self.assertEqual(r1.status_code, 200)
            key = "接入SW|10.0.3.1|snmp"

            # 复制目标
            r_dup = client.post(f"/api/local/targets/{key}/duplicate", headers=hdrs)
            self.assertEqual(r_dup.status_code, 200)
            self.assertEqual(len(rt.get_state_snapshot()["targets"]), 2)

            # 维护时段静默
            r_mute = client.post(f"/api/local/targets/{key}/mute", json={"until_iso": "2099-01-01T00:00:00"}, headers=hdrs)
            self.assertEqual(r_mute.status_code, 200)

            # 更新关键端口与运维备注
            r_meta = client.patch(f"/api/local/targets/{key}/quick-meta", json={"snmp_critical_ports": "1,24", "notes": "上联核心"}, headers=hdrs)
            self.assertEqual(r_meta.status_code, 200)
            saved = next(t for t in rt.get_state_snapshot()["targets"] if t["name"] == "接入SW")
            self.assertEqual(saved["snmp_critical_ports"], "1,24")
            self.assertEqual(saved["notes"], "上联核心")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_local_targets_api -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: 实现 `app/web/routers/targets.py` 与 `app/web/local_app.py` 骨架**

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_local_targets_api -v`
Expected: PASS

```bash
git add app/web/routers/__init__.py app/web/routers/targets.py app/web/local_app.py tests/test_local_targets_api.py
git commit -m "feat(api): add local state/window streams, monitor controls, and full target management routes"
```

---

### Task 7: 系统设置、渠道测试、拓扑保存、本机客户端拉起与 `DualWebServerManager`（阶段 2c-2）

**Files:**
- Create: `app/web/routers/settings_system.py`
- Create: `app/web/servers.py`
- Modify: `app/web/local_app.py`
- Test: `tests/test_local_settings_and_servers.py`

**Interfaces:**
- Consumes: `MonitorRuntime`, `REDACTED_SETTING_KEYS`, `REDACTED_TARGET_KEYS`, `MultiChannelNotifier`, `set_autostart`, `create_desktop_shortcut`, `spawn_clean`, `is_safe_host_argument`
- Produces:
  - `MASK_PLACEHOLDER = "••••••••"`, `merge_masked_secrets(existing, incoming, keys) -> dict[str, Any]`
  - `GET /api/local/settings`（脱敏掩码返回）、`PUT /api/local/settings`（未改掩码保留原值、C1 非回环无密码拦截、联动开机自启与局域网只读实例热重启）
  - `POST /api/local/settings/test-channel`（独立测试企业微信 `wechat`、钉钉 `dingtalk`、飞书 `feishu`、自定义 `custom` 通知发送）
  - `PUT /api/local/topology/layout`（保存拖拽后的拓扑坐标至 `config/topology_layout.json`）
  - `POST /api/local/system/create-shortcut`（调用 `create_desktop_shortcut`）
  - `POST /api/local/system/open-lan-dashboard`（校验局域网大屏已启用并在本机默认浏览器打开）
  - `POST /api/local/system/launch-client`（本机启动 `ssh` / `rdp` / `browser`）
  - `DualWebServerManager`: 分别在独立后台线程运行本机常驻 uvicorn（`127.0.0.1:0`）与可热重启的局域网只读 uvicorn。

- [ ] **Step 1: 编写失败测试 `tests/test_local_settings_and_servers.py`**

```python
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient


class LocalSettingsAndServersTests(unittest.TestCase):
    def test_settings_mask_preservation_c1_guard_channel_test_and_topology_save(self) -> None:
        # Review Focus #1: 未修改的掩码占位符不覆盖真实密钥；补齐渠道测试与拓扑坐标保存接口测试
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager
        from app.web.routers.settings_system import MASK_PLACEHOLDER

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            notifier = mock.Mock()
            notifier.send_test_channel.return_value = (True, "ok")
            settings = {**DEFAULT_SETTINGS, "wechat_webhook": "https://qyapi.weixin.qq.com/real-secret"}
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=[]),
                alert_engine=mock.Mock(settings=settings), notifier=notifier,
                event_queue=queue.Queue(), logger=mock.Mock(), targets=[], settings=settings, tray=None,
            )
            auth = LocalAuthManager(expected_port=19200)
            app = create_local_app(rt, auth, on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            client = TestClient(app, base_url="http://127.0.0.1:19200", client=("127.0.0.1", 50000))
            client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
            hdrs = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19200"}

            got = client.get("/api/local/settings").json()
            self.assertEqual(got["wechat_webhook"], MASK_PLACEHOLDER)

            # C1: 0.0.0.0 无密码必须返回 400
            bad = client.put("/api/local/settings", json={**got, "web_dashboard_enabled": True, "web_dashboard_host": "0.0.0.0", "web_dashboard_password": ""}, headers=hdrs)
            self.assertEqual(bad.status_code, 400)

            # 原样回传 MASK_PLACEHOLDER 保存其他字段时，真实 Webhook 不丢失
            ok = client.put("/api/local/settings", json={**got, "ping_count": 4}, headers=hdrs)
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(rt.get_state_snapshot()["settings"]["wechat_webhook"], "https://qyapi.weixin.qq.com/real-secret")
            self.assertEqual(rt.get_state_snapshot()["settings"]["ping_count"], 4)

            # 保存拓扑坐标
            topo_res = client.put("/api/local/topology/layout", json={"CoreSW": {"x": 120.0, "y": 80.0}}, headers=hdrs)
            self.assertEqual(topo_res.status_code, 200)
            self.assertEqual(cfg.load_topology_layout()["CoreSW"]["x"], 120.0)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_local_settings_and_servers -v`
Expected: FAIL

- [ ] **Step 3: 实现 `app/web/routers/settings_system.py` 与 `app/web/servers.py` 并挂载到 `create_local_app`**

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_local_settings_and_servers -v`
Expected: PASS

```bash
git add app/web/routers/settings_system.py app/web/servers.py app/web/local_app.py tests/test_local_settings_and_servers.py
git commit -m "feat(api): add masked settings, channel test, topology layout, client launcher, and DualWebServerManager"
```

---

### Task 8: 6 大排障工具（含 LLDP 发现）与数据报表/故障复盘/配置包全套接口（阶段 2c-3）

**Files:**
- Create: `app/web/routers/tools_data.py`
- Modify: `app/web/local_app.py`
- Test: `tests/test_local_tools_and_data_api.py`

**Interfaces:**
- Consumes: `LiveDiagManager`, `app.core.topology`, `app.core.endpoint_locator`, `app.core.snmp_profiles`, `app.core.snmp_check`, `app.core.config_backup`, `app.core.ssh_credentials`, `app.core.ops_reports`, `app.core.assets`, `app.core.port_scan`, `app.utils.config`
- Produces（完整对齐规范第 6 节剩余全部功能项）：
  - 拓扑 LLDP：`POST /api/local/tools/lldp-discover`、`POST /api/local/tools/lldp-apply`
  - 终端定位：`POST /api/local/tools/locator`
  - 自定义 OID 模板：`GET / POST / PUT / DELETE /api/local/tools/oid-profiles`、`GET /api/local/tools/oid-profiles/builtin`、`POST /api/local/tools/oid-profiles/probe`
  - 交换机配置备份与 SSH 凭据：`GET / POST / PUT / DELETE /api/local/tools/ssh-credentials`、`POST /api/local/tools/config-backup/bind`、`POST /api/local/tools/config-backup/run`、`GET /api/local/tools/config-backup/snapshots/{device_name}`、`GET /api/local/tools/config-backup/diff`、`POST /api/local/tools/config-backup/forget-host-key`
  - 割接基线对比：`POST /api/local/tools/baseline/capture`、`POST /api/local/tools/baseline/compare`
  - 网段 SNMP 自动发现：`POST /api/local/tools/snmp-discover`
  - 端口测试与流式诊断：`POST /api/local/tools/port-test`、`POST /api/local/tools/diag/start`、`GET /api/local/tools/diag/{task_id}/stream`、`POST /api/local/tools/diag/{task_id}/stop`
  - 数据报表、故障复盘结论与配置包：`GET /api/local/data/export-history.csv`、`GET /api/local/data/export-today-inspection.csv`、`GET /api/local/data/export-assets.csv`、`GET /api/local/data/incidents`、`PUT /api/local/data/incidents/{incident_key}/review`（填写保存故障复盘结论）、`GET /api/local/data/ops-report.html`、`GET /api/local/data/config-bundle.zip`（支持 `?redacted=true`）、`POST /api/local/data/config-bundle/import`（限制 `<= 20 MB`）。

- [ ] **Step 1: 编写失败测试 `tests/test_local_tools_and_data_api.py`**

```python
import io
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient


class LocalToolsAndDataApiTests(unittest.TestCase):
    def test_lldp_apply_incident_review_oid_profiles_and_config_bundle_roundtrip(self) -> None:
        from app.core.runtime import MonitorRuntime
        from app.utils.config import ConfigManager, DEFAULT_SETTINGS
        from app.utils.database import MonitorDatabase
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp))
            cfg.ensure_files()
            db = MonitorDatabase(Path(tmp) / "data" / "monitor.db")
            targets = [
                {"name": "核心SW", "address": "10.0.0.1", "check_type": "snmp", "enabled": True},
                {"name": "接入SW", "address": "10.0.0.2", "check_type": "snmp", "enabled": True},
            ]
            rt = MonitorRuntime(
                config=cfg, database=db, monitor=mock.Mock(is_running=True, is_paused=False, paused_at=None, targets=targets),
                alert_engine=mock.Mock(settings=dict(DEFAULT_SETTINGS)), notifier=mock.Mock(),
                event_queue=queue.Queue(), logger=mock.Mock(), targets=targets, settings=dict(DEFAULT_SETTINGS), tray=None,
            )
            auth = LocalAuthManager(expected_port=19300)
            app = create_local_app(rt, auth, on_show_window=lambda: None)
            auth.issue_bootstrap_file(Path(tmp))
            client = TestClient(app, base_url="http://127.0.0.1:19300", client=("127.0.0.1", 50000))
            client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
            hdrs = {"X-NM-Requested-With": "1", "Origin": "http://127.0.0.1:19300"}

            # LLDP 建议应用写入上游依赖
            r_lldp = client.post(
                "/api/local/tools/lldp-apply",
                json={"suggestions": [{"child_name": "接入SW", "parent_name": "核心SW", "local_port": "GE1/0/24"}]},
                headers=hdrs,
            )
            self.assertEqual(r_lldp.status_code, 200)
            child = next(t for t in rt.get_state_snapshot()["targets"] if t["name"] == "接入SW")
            self.assertEqual(child["parent"], "核心SW")

            # 故障复盘结论写入与 HTML 运维月报导出
            r_rev = client.put("/api/local/data/incidents/inc-1/review", json={"conclusion": "运营商光缆割接已恢复"}, headers=hdrs)
            self.assertEqual(r_rev.status_code, 200)
            r_html = client.get("/api/local/data/ops-report.html?days=7")
            self.assertEqual(r_html.status_code, 200)
            self.assertIn("text/html", r_html.headers["content-type"])

            # 配置包脱敏 ZIP 下载与上传导入校验
            r_zip = client.get("/api/local/data/config-bundle.zip?redacted=true")
            self.assertEqual(r_zip.status_code, 200)
            r_imp = client.post(
                "/api/local/data/config-bundle/import",
                files={"file": ("backup.zip", io.BytesIO(r_zip.content), "application/zip")},
                headers=hdrs,
            )
            self.assertEqual(r_imp.status_code, 200)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_local_tools_and_data_api -v`
Expected: FAIL

- [ ] **Step 3: 实现 `app/web/routers/tools_data.py` 并接入 `create_local_app`**

- [ ] **Step 4: 运行全量检查验证阶段 2 里程碑绿灯**

Run: `python scripts/run_all_checks.py --no-smoke`
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add app/web/routers/tools_data.py app/web/local_app.py tests/test_local_tools_and_data_api.py
git commit -m "feat(api): complete 6 troubleshooting tool endpoints, LLDP apply, incident reviews, and data exports"
```

---

### Task 9: 独立桌面窗口子进程、`wakeup_token` 窗口前置控制流与浏览器退路（阶段 3a）

**Files:**
- Create: `app/desktop_shell.py`
- Modify: [app/utils/autostart.py](../../../app/utils/autostart.py)
- Test: `tests/test_desktop_shell.py`

**Interfaces:**
- Consumes: `app.utils.proc_env.spawn_clean`, `/api/local/show-window`, `/api/local/window-events`
- Produces:
  - `parse_launch_args(argv)` 支持 `autostart`, `ui_window` (`--ui-window`), `browser_mode` (`--browser`), `classic` (`--classic`)
  - `write_runtime_discovery(runtime_dir: Path, port: int, wakeup_token: str) -> Path`（权限 `0600`）与 `notify_existing_instance_to_show(runtime_dir: Path) -> bool`
  - `WindowSupervisor`:
    - `open_or_focus() -> None`（子进程存活时通过守护进程向 `/api/local/window-events` 推送 `focus_window`；未启动时生成 `bootstrap.html` 并拉起 `--ui-window` 子进程；若子进程返回 `EXIT_WEBVIEW_UNAVAILABLE = 42` 或指定 `--browser`，自动调用系统浏览器 `--app=` 打开 `bootstrap.html`）
  - `run_ui_window_subprocess(argv: Sequence[str]) -> int`：零监控核心模块导入，读取 `runtime.json` 中的 `port` 与 `wakeup_token`，在后台线程携带 `X-NM-Wakeup-Token` 监听 `http://127.0.0.1:<port>/api/local/window-events`（无需浏览器 Cookie），收到 `focus_window` 时在窗口实例上调用 `restore()` 与 `show()`。

- [ ] **Step 1: 编写失败测试 `tests/test_desktop_shell.py`**

```python
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class DesktopShellTests(unittest.TestCase):
    def test_parse_launch_args_and_runtime_discovery_wakeup(self) -> None:
        from app.desktop_shell import read_runtime_discovery, write_runtime_discovery
        from app.utils.autostart import parse_launch_args

        flags = parse_launch_args(["--autostart", "--browser", "--classic", "--ui-window"])
        self.assertTrue(all(flags[k] for k in ("autostart", "browser_mode", "classic", "ui_window")))

        with tempfile.TemporaryDirectory() as tmp:
            write_runtime_discovery(Path(tmp), port=19876, wakeup_token="tok-123")
            info = read_runtime_discovery(Path(tmp))
            self.assertEqual(info, {"port": 19876, "wakeup_token": "tok-123"})

    def test_supervisor_emits_focus_via_wakeup_stream_or_falls_back_to_browser_app(self) -> None:
        from app.desktop_shell import EXIT_WEBVIEW_UNAVAILABLE, WindowSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp) / "bootstrap.html"
            boot.write_text("<html></html>", encoding="utf-8")
            focused = []
            sup = WindowSupervisor(Path(tmp), lambda: boot, lambda: focused.append(True), mock.Mock())
            alive = mock.Mock()
            alive.poll.return_value = None
            sup._proc = alive
            sup.open_or_focus()
            self.assertEqual(len(focused), 1)

            exited = mock.Mock()
            exited.poll.return_value = EXIT_WEBVIEW_UNAVAILABLE
            with mock.patch("app.desktop_shell.spawn_clean", return_value=exited), \
                    mock.patch("app.desktop_shell.open_in_system_browser_app") as browser_mock:
                sup._proc = None
                sup.open_or_focus()
                sup.handle_child_exit_if_needed()
                browser_mock.assert_called_once()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_desktop_shell -v`
Expected: FAIL

- [ ] **Step 3: 实现 `app/desktop_shell.py` 并更新 `app/utils/autostart.py`**

- [ ] **Step 4: 运行测试并提交**

Run: `python -B -m unittest tests.test_desktop_shell tests.test_single_instance_lock -v`
Expected: PASS

```bash
git add app/desktop_shell.py app/utils/autostart.py tests/test_desktop_shell.py
git commit -m "feat(shell): implement isolated window subprocess with wakeup-token focus stream and browser fallback"
```

---

### Task 10: 【阶段 3 前置门禁】最小 `onedir` 打包与麒麟（amd64/arm64）+ Windows 桌面窗口真机验证

> [!WARNING]
> **高风险前置门禁（Spec 第 8 节阶段 3 & 第 10.1 节）**：在开始编写 4 个复杂 Vue 页面任务之前，必须先用最小自包含探测页打通 `onedir` 打包并在目标机器验证：① 核实麒麟目标机 `ldd --version` 基线；② 验证 `pywebview`（或无 WebKitGTK 时系统浏览器 `--app=` 退路）打开 `bootstrap.html` → `200 OK` 同源跳转 `/` → 携带 `SameSite=Strict` 会话调用 `/api/local/bootstrap-state` → 按 `F5` 刷新不断权；③ 验证 `LD_LIBRARY_PATH` 净化后拉起外部浏览器不崩溃。门禁未通过前暂停进入 Task 11。

**Files:**
- Create: `scripts/verify_window_gate.py`
- Create: `scripts/check_glibc_floor.py`
- Modify: [build.spec](../../../build.spec)
- Test: `tests/test_glibc_and_packaging_gate.py`

**Interfaces:**
- Produces:
  - `scripts/check_glibc_floor.py`: `max_glibc_version_in_dir(dist_dir: Path) -> tuple[int, ...]`（在 Linux 上调用 `objdump -T` 扫描 `onedir` 产物中全部二进制与 `.so` 的 `GLIBC_x.y` 符号，超出 `--max-glibc` 阈值时返回非 0 退出码）。
  - `scripts/verify_window_gate.py`: 启动最小 `DualWebServerManager` + `WindowSupervisor` 自检页，在页面内自动完成引导交换、发起一次携带 `X-NM-Requested-With: 1` 的写请求、自动执行一次 `location.reload()` 模拟 `F5` 刷新并将自检通过结果回写后台日志。
  - `build.spec` 切换为 `COLLECT` `onedir` 目录模式（包含 `app/web_static` 若存在、`assets`、`pysnmp` 及 FastAPI/uvicorn/pywebview 隐藏导入）。

- [ ] **Step 1: 在麒麟目标机器终端确认 `glibc` 与 WebKitGTK 现状（记录基线）**

Run on target Kylin OS machine: `ldd --version && cat /etc/.kyinfo; dpkg -l | grep -E "webkit2gtk|gir1.2-webkit2"`
Expected: 确认 `glibc` 版本号（如 `2.28` 或 `2.31`）并锁定 `scripts/check_glibc_floor.py` 的默认 `--max-glibc` 参数（若目标机含 `2.28` 则锁定 `2.28`，否则 `2.31`）。

- [ ] **Step 2: 编写失败测试 `tests/test_glibc_and_packaging_gate.py`**

```python
import unittest
from scripts.check_glibc_floor import parse_max_glibc_from_objdump


class GlibcFloorTests(unittest.TestCase):
    def test_parses_highest_glibc_symbol_and_detects_violation(self) -> None:
        sample = """
        0000000000000000      DF *UND*  0000000000000000  GLIBC_2.17 memcpy
        0000000000000000      DF *UND*  0000000000000000  GLIBC_2.34 __libc_start_main
        """
        self.assertEqual(parse_max_glibc_from_objdump(sample), (2, 34))
```

- [ ] **Step 3: 运行测试确认失败，随后实现 `check_glibc_floor.py`、`verify_window_gate.py` 并更新 `build.spec` 为 `onedir`**

Run: `python -B -m unittest tests.test_glibc_and_packaging_gate -v`
Expected: 初次 FAIL，实现后 PASS

- [ ] **Step 4: 在 Windows 与麒麟 amd64 / arm64 构建并执行最小窗口门禁验证**

Run: `python -m PyInstaller --clean --noconfirm build.spec` & 运行 `verify_window_gate.py`（在 Windows WebView2、麒麟 WebKitGTK 及 `--browser` 退路模式下确认首跳登录与 `F5` 刷新日志均输出 `WINDOW_GATE_OK`）
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add build.spec scripts/check_glibc_floor.py scripts/verify_window_gate.py tests/test_glibc_and_packaging_gate.py
git commit -m "build(gate): switch build.spec to onedir and add glibc floor + cross-platform window gate checks"
```

---

### Task 11: 前端工程初始化、苹果风格设计令牌、基础控件库与实时 Store（阶段 3b）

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
- Consumes: `/api/local/*`, `/api/*`, [2026-12-04-web-ui-prototype.html](../specs/2026-12-04-web-ui-prototype.html)
- Produces:
  - `vite.config.ts` 构建输出至 `../app/web_static`（`base: "./"`，零外链）
  - `tokens.css`: 严格实现 7.2~7.4 色彩与字号（最小字号 `12px`、弱装饰色不用于文字、`.stale-dim` 暂停/断连降饱和度置灰）
  - `NmStatusBadge`: 形状 + 颜色双重编码（正常态文字用 `#1D1D1F` 不染绿）
  - `apiClient`（自动对写请求注入 `X-NM-Requested-With: 1`）与 `useMonitorStore()`（SSE 实时同步、断连置 `isStale = true` 并退回 5000ms 轮询、活动故障时闪烁 `document.title`）。

- [ ] **Step 1: 初始化 `frontend/` 配置文件并安装前端依赖**

Run: `npm --prefix frontend install`
Expected: `frontend/package-lock.json` 生成

- [ ] **Step 2: 编写失败单测 `frontend/src/__tests__/design_system_and_store.spec.ts`**

```typescript
import { describe, expect, it, vi, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import NmStatusBadge from "../components/ui/NmStatusBadge.vue";
import { buildRequestHeaders } from "../api/client";
import { useMonitorStore } from "../stores/monitor";

describe("Apple Design System & Monitor Store", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
  });

  it("renders distinct geometric shape classes and keeps normal status text uncolored", () => {
    const down = mount(NmStatusBadge, { props: { status: "down" } });
    expect(down.find(".shape-square").exists()).toBe(true);
    expect(down.text()).toContain("故障");

    const up = mount(NmStatusBadge, { props: { status: "up" } });
    expect(up.find(".shape-dot").exists()).toBe(true);
    expect(up.find(".status-ok-text").exists()).toBe(true);
  });

  it("attaches X-NM-Requested-With header on all mutating HTTP methods", () => {
    expect(buildRequestHeaders("GET")).not.toHaveProperty("X-NM-Requested-With");
    expect(buildRequestHeaders("POST")["X-NM-Requested-With"]).toBe("1");
    expect(buildRequestHeaders("PUT")["X-NM-Requested-With"]).toBe("1");
    expect(buildRequestHeaders("PATCH")["X-NM-Requested-With"]).toBe("1");
    expect(buildRequestHeaders("DELETE")["X-NM-Requested-With"]).toBe("1");
  });

  it("marks UI stale and falls back to 5s polling when SSE disconnects", async () => {
    const store = useMonitorStore();
    const pollSpy = vi.spyOn(store, "fetchSnapshotOnce").mockResolvedValue();
    store.handleSseDisconnected();
    expect(store.connectionLost).toBe(true);
    expect(store.isStaleView).toBe(true);
    await vi.advanceTimersByTimeAsync(5100);
    expect(pollSpy).toHaveBeenCalled();
  });
});
```

- [ ] **Step 3: 运行 Vitest 确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 4: 实现 `tokens.css`、7 个基础 UI 组件、`api/client.ts` 与 `stores/monitor.ts`**

- [ ] **Step 5: 运行类型检查、单测与静态构建（断言产物零外链）并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS，`app/web_static/index.html` 生成

```bash
git add frontend/ .gitignore
git commit -m "feat(frontend): add Vue 3 + Reka UI Apple design system, API guard headers, and SSE store"
```

---

### Task 12: 工作台壳层、概览页（含 24h 稳定性）、目标列表页与右侧详情/编辑抽屉（阶段 4a）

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
- Consumes: `useMonitorStore()`, `apiClient`, ECharts 折线图按需模块
- Produces:
  - 壳层联动：暂停或断连时表格加 `.stale-dim` 置灰、顶栏显示“最后更新于 …”、侧栏底部状态同步变更；
  - `OverviewView`: 核心统计、待处理异常与根因抑制跳转、今日网页巡检卡片（开始/重测失败项）、证书与维保临期卡片、**近 24 小时稳定性排行表格**；
  - `TargetsView`: `table-layout: fixed` + `.cell-ellipsis` + `title` 悬停全文（1280px/1440px 下绝不截断右端故障原因列）、分段筛选、搜索、分组、标准 `40px` / 紧凑 `31px` 行高切换、右键与 `⋯` 菜单（含复制目标、30m/2h/维护时段静默、排障）、空状态三入口；
  - `TargetDetailSheet`: `1h/6h/24h` 延迟/CPU/内存/温度四指标曲线、24/48 口面板矩阵与关键口点击切换（正常硬件状态文字使用 `#1D1D1F` 不染绿）、内嵌流式持续 Ping/路由追踪终端（含停止）、状态跳变时间线与运维备注自动保存；
  - `TargetEditSheet`: 全字段新建/编辑抽屉及 **“保存前测试连接”**。

- [ ] **Step 1: 编写失败组件测试 `frontend/src/__tests__/targets_and_detail.spec.ts`**

```typescript
import { describe, expect, it, vi, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import TargetsView from "../views/TargetsView.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import { useMonitorStore } from "../stores/monitor";

describe("Targets Table & Slide-out Detail Sheet", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("shows 3-action onboarding empty state when target list is empty", () => {
    const store = useMonitorStore();
    store.targets = [];
    const wrapper = mount(TargetsView);
    expect(wrapper.text()).toContain("添加");
    expect(wrapper.text()).toContain("SNMP");
    expect(wrapper.text()).toContain("批量导入");
  });

  it("sorts fault rows first, keeps normal rows uncolored, and dims table when paused", async () => {
    const store = useMonitorStore();
    store.targets = [
      { key: "ok|1|ping", name: "正常交换机", address: "10.0.0.1", check_type: "ping", status: "up", latency: 1.5, group: "默认" },
      { key: "bad|2|ping", name: "故障交换机", address: "10.0.0.2", check_type: "ping", status: "down", error_msg: "ICMP 超时", group: "默认" },
    ];
    store.paused = true;
    const wrapper = mount(TargetsView);
    const rows = wrapper.findAll("tbody tr");
    expect(rows[0].text()).toContain("故障交换机");
    expect(rows[0].classes()).toContain("row-down");
    expect(rows[1].classes()).not.toContain("row-down");
    expect(wrapper.find(".table-card").classes()).toContain("stale-dim");
  });

  it("toggles critical port in TargetDetailSheet and hides admin actions in readonly mode", async () => {
    const patchSpy = vi.fn().mockResolvedValue({});
    const wrapper = mount(TargetDetailSheet, {
      props: {
        open: true,
        readonlyMode: true,
        target: { key: "sw|1|snmp", name: "SW", address: "10.0.0.1", check_type: "snmp", status: "up", snmp_critical_ports: "1,24" },
        onSaveQuickMeta: patchSpy,
      },
    });
    expect(wrapper.text()).not.toContain("SSH 终端");
    expect(wrapper.text()).not.toContain("编辑目标");
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 3: 实现壳层、`OverviewView`、`TargetsView`、`TargetDetailSheet`、`TargetEditSheet` 与 `MetricTrendChart`**

- [ ] **Step 4: 运行测试与构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS

```bash
git add frontend/src/
git commit -m "feat(frontend): implement workbench shell, overview with 24h stability, fixed-layout targets table, and detail/edit sheets"
```

---

### Task 13: 沉浸式 `#090B10` 深色监控大屏与 ECharts 交互拓扑页（阶段 4b）

**Files:**
- Create: `frontend/src/views/NocWallView.vue`
- Create: `frontend/src/views/TopologyView.vue`
- Create: `frontend/src/components/topology/LldpDiscoverySheet.vue`
- Test: `frontend/src/__tests__/noc_wall_and_topology.spec.ts`

**Interfaces:**
- Consumes: `useMonitorStore()`, ECharts (`GraphChart`, `PieChart`), `/api/topology`, `/api/local/topology/layout`, `/api/local/tools/lldp-*`
- Produces:
  - `NocWallView`: 进入时隐藏浅色侧栏与工作台顶栏；右上圆环指标明确命名为 **“当前设备在线率”**；失联/故障设备显示 `CPU — · 内存 —` 而非 `0%`；暂停或断连时显示顶部琥珀色横幅并将态势卡片整体 `.stale-dim` 置灰；支持 12 秒自动分页轮播、`F11` 全屏与 `Esc` 返回工作台（局域网只读模式隐藏返回管理台入口）。
  - `TopologyView` & `LldpDiscoverySheet`: 基于上游依赖分层展示节点与连线染色，拖拽节点自动调用 `PUT /api/local/topology/layout` 持久化，集成 LLDP 邻居扫描与勾选写入上游依赖抽屉。

- [ ] **Step 1: 编写失败测试 `frontend/src/__tests__/noc_wall_and_topology.spec.ts`**

```typescript
import { describe, expect, it, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import NocWallView from "../views/NocWallView.vue";
import { useMonitorStore } from "../stores/monitor";

describe("Immersive NOC Wall", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("labels online ratio unambiguously, hides 0% bars on down nodes, and dims when paused", () => {
    const store = useMonitorStore();
    store.paused = true;
    store.targets = [
      { key: "sw|1|snmp", name: "失联汇聚", address: "10.0.3.1", check_type: "snmp", status: "down", cpu: 0, mem: 0, error_msg: "SNMP 超时" },
    ];
    const wrapper = mount(NocWallView, { props: { readonlyMode: false } });
    expect(wrapper.text()).toContain("当前设备在线率");
    expect(wrapper.text()).not.toContain("CPU 0%");
    expect(wrapper.text()).toContain("CPU —");
    expect(wrapper.find("#noc-kpi-row").classes()).toContain("stale-dim");
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 3: 实现 `NocWallView.vue`、`TopologyView.vue` 与 `LldpDiscoverySheet.vue`**

- [ ] **Step 4: 运行测试与构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS

```bash
git add frontend/src/
git commit -m "feat(frontend): implement immersive #090B10 NOC wall and interactive topology with LLDP sheet"
```

---

### Task 14: 苹果风 5 分区设置页、6 大排障工具抽屉与数据报表中心（阶段 4c）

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
- Consumes: Task 7 & Task 8 全部 `/api/local/settings*`、`/api/local/system/*`、`/api/local/tools/*`、`/api/local/data/*` 接口
- Produces:
  - `SettingsView`: 5 个独立切换分区（通知与机器人、告警策略、检测参数、局域网大屏与启动、关于网哨——每个分区仅展示对应设置组，互不混排），支持各渠道独立测试发送、C1 局域网无密码前端拦截、开机自启、默认启动视图、创建桌面快捷方式与打开局域网大屏；
  - `ToolsView` + 6 个右侧宽幅工具抽屉（IP/MAC 定位、自定义 OID 编辑与真机探测、交换机配置备份/彩色 Diff/SSH 凭据管理/Host Key 重置、割接基线对比、网段 SNMP 发现、流式 Ping/Tracert/端口测试）；
  - `DataReportsView`: 近 7/30 天故障归档与复盘结论保存、导出 HTML 运维月报、导出历史/巡检/资产台账 CSV、配置包 ZIP 完整/脱敏下载与上传恢复。
  - 完成后将拓扑页、工具抽屉、数据报表页与目标编辑抽屉截图交维护者视觉复核（对齐 Spec 7.7 / 11.9）。

- [ ] **Step 1: 编写失败测试 `frontend/src/__tests__/settings_tools_reports.spec.ts`**

```typescript
import { describe, expect, it, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import SettingsView from "../views/SettingsView.vue";
import ToolsView from "../views/ToolsView.vue";

describe("Grouped Settings & Tools Center", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("isolates settings sections cleanly and blocks passwordless 0.0.0.0 LAN exposure", async () => {
    const wrapper = mount(SettingsView, {
      props: {
        initialSettings: {
          wechat_enabled: true,
          web_dashboard_enabled: true,
          web_dashboard_host: "0.0.0.0",
          web_dashboard_password: "",
        },
      },
    });
    // 默认在“通知与机器人”分区，不混排开机自启项
    expect(wrapper.text()).toContain("企业微信");
    expect(wrapper.text()).not.toContain("开机自动静默启动");

    // 切换到“局域网大屏与启动”分区并校验无密码拦截
    await wrapper.find('[data-stab="lan"]').trigger("click");
    expect(wrapper.text()).toContain("开机自动静默启动");
    await wrapper.find('[data-testid="save-settings"]').trigger("click");
    expect(wrapper.text()).toContain("密码");
  });

  it("renders all 6 troubleshooting tool cards and opens corresponding slide-out sheet", async () => {
    const wrapper = mount(ToolsView);
    const cards = wrapper.findAll('[data-testid^="tool-card-"]');
    expect(cards.length).toBe(6);
    await wrapper.find('[data-testid="tool-card-backup"]').trigger("click");
    expect(wrapper.text()).toContain("SSH");
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `npm --prefix frontend test -- --run`
Expected: FAIL

- [ ] **Step 3: 实现 `SettingsView`、`ToolsView`（及 6 个工具抽屉）与 `DataReportsView`**

- [ ] **Step 4: 运行前端全量检查与构建并提交**

Run: `npm --prefix frontend run typecheck` & `npm --prefix frontend test -- --run` & `npm --prefix frontend run build`
Expected: PASS

```bash
git add frontend/src/
git commit -m "feat(frontend): complete 5-section grouped settings, 6 tool sheets, and data/reports center"
```

---

### Task 15: 默认入口切换、便携版打包、Windows 双安装包、低 glibc 容器 CI 与自检升级（阶段 5）

**Files:**
- Modify: [app/main.py](../../../app/main.py)
- Create: `build_portable.spec`
- Modify: [installer/NetworkMonitor.iss](../../../installer/NetworkMonitor.iss)
- Modify: [scripts/build_kylin.sh](../../../scripts/build_kylin.sh)
- Modify: [.github/workflows/release.yml](../../../.github/workflows/release.yml)
- Modify: [scripts/run_all_checks.py](../../../scripts/run_all_checks.py)
- Modify: [ROADMAP.md](../../../ROADMAP.md)
- Test: `tests/test_entrypoint_and_ci_config.py`

**Interfaces:**
- Consumes: Task 1–14 全部前后端与打包门禁组件
- Produces:
  - `app/main.py`: 顶部极速分流 `--ui-window`；抢锁失败时调用 `notify_existing_instance_to_show()` 唤醒已有窗口；默认启动新 Web 桌面界面，支持 `--browser` 强制浏览器模式与 `--classic` 回退旧 Tkinter 界面（保留一个发布周期）。
  - `build_portable.spec`: 单文件便携版打包配方（与 `build.spec` 的安装版 `onedir` 并存）。
  - `installer/NetworkMonitor.iss`: 打包 `dist\NetworkMonitor\*` 目录产物，支持默认精简安装包与 `#ifdef BundleWebView2` 内网完整安装包双编译。
  - `.github/workflows/release.yml` & `scripts/build_kylin.sh`:
    1. 新增 `build-frontend` job（Node LTS 构建 `app/web_static/` 构件）；
    2. Linux 构建 job 在 `ubuntu-22.04`（amd64）与 `ubuntu-22.04-arm`（arm64）宿主机上**通过 Docker 运行低 glibc 官方多架构容器**（默认 `quay.io/pypa/manylinux_2_28_x86_64` 与 `quay.io/pypa/manylinux_2_28_aarch64`，直接使用容器内预编译的 `/opt/python/cp313-cp313/bin/python` 创建虚拟环境并执行 PyInstaller `onedir` 与 `onefile` 打包，随后运行 `python scripts/check_glibc_floor.py --max-glibc 2.28 dist/NetworkMonitor` 强制校验最高 `GLIBC_` 符号不超标）；
    3. `.deb` `DEBIAN/control` 设置 `Depends: libc6, iputils-ping` 与 `Recommends: libwebkit2gtk-4.1-0 | libwebkit2gtk-4.0-37, gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0, pulseaudio-utils | alsa-utils`。
  - `scripts/run_all_checks.py`: 新增前端检查阶段（TypeScript + Vitest + Vite build），更新 `stage_smoke` 使用 `--autostart` 静默守护启动并校验本机引导/SSE 与只读接口三个自检目标全 `up`，更新 `stage_build` 适配 `onedir` 产物路径，新增可选 `--with-e2e`。

- [ ] **Step 1: 编写失败测试 `tests/test_entrypoint_and_ci_config.py`**

```python
import unittest
from pathlib import Path
from unittest import mock


class EntrypointAndCiConfigTests(unittest.TestCase):
    def test_ui_window_flag_short_circuits_before_single_instance_guard(self) -> None:
        import app.main as main_mod

        with mock.patch("app.main.run_ui_window_subprocess", return_value=0) as ui_mock, \
                mock.patch("app.main.SingleInstanceGuard") as guard_mock:
            main_mod.run(["--ui-window", "--boot", "x"])
            ui_mock.assert_called_once()
            guard_mock.assert_not_called()

    def test_release_workflow_and_kylin_script_enforce_glibc_floor_and_recommends(self) -> None:
        root = Path(__file__).resolve().parents[1]
        wf = (root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        kylin_sh = (root / "scripts" / "build_kylin.sh").read_text(encoding="utf-8")
        self.assertIn("manylinux_2_28", wf)
        self.assertIn("check_glibc_floor.py", wf)
        self.assertIn("Recommends:", wf)
        self.assertIn("Recommends:", kylin_sh)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -B -m unittest tests.test_entrypoint_and_ci_config -v`
Expected: FAIL

- [ ] **Step 3: 更新 `app/main.py`、`build_portable.spec`、`NetworkMonitor.iss`、`build_kylin.sh`、`release.yml`、`run_all_checks.py` 与 `ROADMAP.md`**

- [ ] **Step 4: 运行完整 `run_all_checks.py`（含前端阶段与真实进程端到端冒烟）**

Run: `python scripts/run_all_checks.py`
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add app/main.py build_portable.spec installer/NetworkMonitor.iss scripts/build_kylin.sh .github/workflows/release.yml scripts/run_all_checks.py ROADMAP.md tests/test_entrypoint_and_ci_config.py
git commit -m "feat(release): switch default UI, add manylinux_2_28 glibc-checked builds, and update smoke runner"
```

---

### Task 16: 移除旧 Tkinter 界面与全部 `tkinter` 残留依赖（阶段 6，下一版本执行）

> [!IMPORTANT]
> 按 Spec 第 8 节与 11.8 节决定：保留 `--classic` 过渡一个发布周期并完成三平台验收后执行本任务，彻底移除 `tkinter`。

**Files:**
- Delete: `app/gui/`
- Modify: [app/main.py](../../../app/main.py)
- Modify: [app/utils/shortcut.py](../../../app/utils/shortcut.py)
- Modify: [scripts/run_all_checks.py](../../../scripts/run_all_checks.py)
- Modify: [.github/workflows/release.yml](../../../.github/workflows/release.yml)
- Modify / Delete: 清理 `tests/test_ui_workbench.py`、`tests/test_monitor_wall.py`、`tests/test_gui_background.py` 及 `tests/test_web_dashboard_exposure.py` 中的 `SettingsDialogValidationTests`
- Test: `tests/test_zero_tkinter_imports.py`

**Interfaces:**
- Produces: 全仓 `app/`、`scripts/`、`tests/` 零 `tkinter` 与 `app.gui` 导入（无 `python3-tk` 的干净 Linux 环境可直接运行全量测试）。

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
Expected: FAIL

- [ ] **Step 3: 删除 `app/gui/`、移除 `--classic` 分支并清理 `shortcut.py`、`run_all_checks.py`、`release.yml` 及旧 GUI 单测**

- [ ] **Step 4: 运行全量自检与打包检查**

Run: `python scripts/run_all_checks.py --with-build`
Expected: PASS

- [ ] **Step 5: 提交代码**

```bash
git add -A
git commit -m "chore(cleanup): remove legacy Tkinter GUI and all python3-tk dependencies"
```
