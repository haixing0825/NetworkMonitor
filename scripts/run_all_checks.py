"""Run every check for the project and print one summary.

Usage (from the project root, with the project's Python environment):

    python scripts/run_all_checks.py                # all default stages
    python scripts/run_all_checks.py --no-smoke     # skip the end-to-end app run
    python scripts/run_all_checks.py --with-build   # also build both PyInstaller editions
    python scripts/run_all_checks.py --with-e2e     # also open the real window (window gate)

Stages:
  1. 环境检查   Python >= 3.10, dependencies, tkinter, a display (Linux: xvfb-run)
  2. 语法编译   every .py file under app/, tests/, scripts/
  3. 静态检查   ruff (F, B, E9, PLE) — skipped with a hint if ruff is not installed
  4. 前端检查   TypeScript type check + Vitest + Vite build (needs Node.js / npm)
  5. 单元测试   the whole tests/ suite
  6. 冒烟测试   starts the real daemon (--autostart) from a throw-away copy with its
                own config; checks the local service (runtime.json, health, the
                token-guarded window-events stream, session guard), waits until
                the ping/TCP/HTTP self-check targets are "up" through the LAN
                read-only API, then stops it with SIGTERM and expects a clean exit
  7. 打包检查   (only with --with-build) PyInstaller build.spec (onedir) and
                build_portable.spec (onefile); on Linux also reports the glibc floor
  8. 窗口端到端 (only with --with-e2e) app.main --window-gate --browser: opens the
                UI in a browser --app= window and checks bootstrap, session and CSRF

Each stage's full output is saved under test-reports/<timestamp>/.
Exit code: 0 when nothing failed, 1 otherwise. Uses only the standard library.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_MODULES = (
    "requests", "pystray", "PIL", "pysnmp", "pyasn1", "paramiko", "cryptography",
    "fastapi", "uvicorn", "multipart", "webview",
)
# Log lines that are expected in headless/CI environments and not failures.
KNOWN_LOG_ERRORS = (
    "启动系统托盘失败",  # pystray's Xlib backend cannot show a CJK title on bare X / xvfb
)


@dataclass
class StageResult:
    name: str
    status: str  # PASS / FAIL / SKIP
    seconds: float
    detail: str = ""


class Runner:
    def __init__(self, report_dir: Path) -> None:
        self.report_dir = report_dir
        self.results: list[StageResult] = []
        self.gui_prefix: list[str] = []  # e.g. ["xvfb-run", "-a"] on headless Linux

    def run(self, name: str, func) -> StageResult:
        print(f"\n=== {name} ===", flush=True)
        start = time.monotonic()
        try:
            status, detail = func()
        except Exception as error:  # a broken stage must not hide the others
            status, detail = "FAIL", f"脚本内部异常：{error!r}"
        result = StageResult(name, status, time.monotonic() - start, detail)
        self.results.append(result)
        print(f"--> {status}  {detail}", flush=True)
        return result

    def command(self, log_name: str, args: list[str], *, timeout: float, env: dict | None = None,
                cwd: Path = ROOT) -> tuple[int, str]:
        """Run a command, save its output to the report dir, return (exit code, output)."""
        try:
            completed = subprocess.run(
                args, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, check=False,
            )
            code, output = completed.returncode, (completed.stdout or "") + (completed.stderr or "")
        except subprocess.TimeoutExpired as error:
            code = -1
            output = f"超时（{timeout:.0f} 秒）\n{error.stdout or ''}{error.stderr or ''}"
        (self.report_dir / log_name).write_text(output, encoding="utf-8")
        return code, output


# --------------------------------------------------------------------------- stages

def stage_environment(runner: Runner) -> tuple[str, str]:
    problems: list[str] = []
    notes: list[str] = [f"Python {sys.version.split()[0]}"]
    if sys.version_info < (3, 10):
        problems.append("需要 Python 3.10 或更高版本")
    # find_spec checks installation without importing: importing pystray
    # needs a display, which headless runs only get later via xvfb-run.
    missing = [module for module in REQUIRED_MODULES if importlib.util.find_spec(module) is None]
    if missing:
        problems.append(f"缺少依赖：{', '.join(missing)}（执行 pip install -r requirements.txt）")
    try:
        import tkinter  # noqa: F401
    except Exception:
        problems.append("缺少 tkinter（Linux：apt install python3-tk）")

    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        if shutil.which("xvfb-run"):
            runner.gui_prefix = ["xvfb-run", "-a"]
            notes.append("无图形界面，界面相关测试使用 xvfb-run")
        else:
            problems.append("没有图形显示，也没有 xvfb-run（apt install xvfb），界面测试无法运行")
    if problems:
        return "FAIL", "；".join(problems)
    return "PASS", "，".join(notes)


def stage_compile(runner: Runner) -> tuple[str, str]:
    code, output = runner.command(
        "compile.log", [sys.executable, "-m", "compileall", "-q", "app", "tests", "scripts"], timeout=300,
    )
    if code != 0:
        return "FAIL", "存在语法错误，详见 compile.log"
    files = sum(1 for folder in ("app", "tests", "scripts") for _ in (ROOT / folder).rglob("*.py"))
    return "PASS", f"{files} 个 .py 文件编译通过"


def stage_lint(runner: Runner) -> tuple[str, str]:
    ruff = shutil.which("ruff")
    command = [ruff] if ruff else None
    if command is None:
        if importlib.util.find_spec("ruff") is None:
            return "SKIP", "未安装 ruff（pip install ruff 后可启用）"
        command = [sys.executable, "-m", "ruff"]
    code, output = runner.command(
        "lint.log", [*command, "check", "app", "tests", "scripts", "--select", "F,B,E9,PLE"], timeout=300,
    )
    if code != 0:
        found = next((line for line in output.splitlines() if line.startswith("Found ")), "ruff 报告了问题")
        return "FAIL", f"{found}（详见 lint.log）"
    return "PASS", "ruff 无告警"


def stage_frontend(runner: Runner) -> tuple[str, str]:
    npm = shutil.which("npm")
    if npm is None:
        if (ROOT / "app" / "web_static" / "index.html").exists():
            return "SKIP", "未安装 Node.js/npm，沿用已构建的 app/web_static"
        return "FAIL", "未安装 Node.js/npm，且没有已构建的 app/web_static（界面无法打开）"
    frontend = ROOT / "frontend"
    steps = [("typecheck", [npm, "run", "typecheck"]), ("vitest", [npm, "exec", "--", "vitest", "--run"]),
             ("build", [npm, "run", "build"])]
    if not (frontend / "node_modules").exists():
        steps.insert(0, ("install", [npm, "ci", "--no-audit", "--no-fund"]))
    for name, args in steps:
        code, output = runner.command(f"frontend-{name}.log", args, timeout=900, cwd=frontend)
        if code != 0:
            return "FAIL", f"前端 {name} 失败，详见 frontend-{name}.log"
    tests = next((line.strip() for line in output_lines(runner, "frontend-vitest.log") if line.strip().startswith("Tests ")), "")
    return "PASS", f"类型检查通过；{tests or 'Vitest 通过'}；构建产物无外部资源"


def output_lines(runner: Runner, log_name: str) -> list[str]:
    path = runner.report_dir / log_name
    return path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []


def stage_unit_tests(runner: Runner) -> tuple[str, str]:
    code, output = runner.command(
        "unittest.log",
        [*runner.gui_prefix, sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
        timeout=1800,
    )
    ran = next((line for line in output.splitlines() if line.startswith("Ran ")), "未统计到测试数")
    if code != 0:
        failed = [line for line in output.splitlines() if line.startswith(("FAIL:", "ERROR:"))]
        listing = "；".join(failed[:5]) + (f" 等 {len(failed)} 项" if len(failed) > 5 else "")
        return "FAIL", f"{ran}，失败：{listing or '见日志'}（详见 unittest.log）"
    return "PASS", ran


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_json(url: str) -> object:
    with urllib.request.urlopen(url, timeout=3) as response:  # noqa: S310 - local test server
        return json.loads(response.read().decode("utf-8"))


def _local_checks(runtime_json: Path) -> list[str]:
    """Problems with the daemon's local management service (empty when healthy)."""
    try:
        info = json.loads(runtime_json.read_text(encoding="utf-8"))
        base = f"http://127.0.0.1:{int(info['port'])}"
    except (OSError, ValueError, KeyError):
        return ["runtime.json 缺失或格式错误（二次启动将无法唤醒窗口）"]
    problems = []
    try:
        if _get_json(f"{base}/api/health").get("status") != "ok":  # type: ignore[union-attr]
            problems.append("本机服务 /api/health 异常")
    except Exception as error:
        problems.append(f"本机服务无响应：{error}")
    request = urllib.request.Request(f"{base}/api/local/window-events", headers={"X-NM-Wakeup-Token": str(info.get("wakeup_token"))})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - local test server
            if "text/event-stream" not in response.headers.get("content-type", ""):
                problems.append("窗口控制事件流不是 SSE")
    except Exception as error:
        problems.append(f"窗口控制事件流（唤醒令牌）不可用：{error}")
    try:
        urllib.request.urlopen(f"{base}/api/local/bootstrap-state", timeout=5)  # noqa: S310
        problems.append("本机管理接口未经引导会话即可访问")
    except urllib.error.HTTPError as error:
        if error.code != 401:
            problems.append(f"未登录访问管理接口应返回 401，实际 {error.code}")
    except Exception as error:
        problems.append(f"本机管理接口无响应：{error}")
    return problems


def stage_smoke(runner: Runner, wait_seconds: float) -> tuple[str, str]:
    """Start the real daemon in a throw-away folder and check it end to end."""
    workdir = Path(tempfile.mkdtemp(prefix="nm-smoke-"))
    process = None
    out_log = None
    try:
        # A copy keeps the app's config/, data/ and logs/ out of the project
        # (and out of any real installation in the same folder).
        shutil.copytree(ROOT / "app", workdir / "app", ignore=shutil.ignore_patterns("__pycache__"))
        if (ROOT / "assets").exists():
            shutil.copytree(ROOT / "assets", workdir / "assets")
        port = _free_port()
        config_dir = workdir / "config"
        config_dir.mkdir()
        settings = {
            "config_version": 3,
            "web_dashboard_enabled": True, "web_dashboard_host": "127.0.0.1",
            "web_dashboard_port": port, "web_dashboard_password": "",
            "daily_report_enabled": False, "config_backup_enabled": False,
            "wechat_enabled": False, "desktop_alert_sound_enabled": False,
            "startup_view": "workbench",
        }
        # The targets point at the app's own LAN server, so every checker
        # (ping, TCP, HTTP) is exercised without any outside network.
        targets = [
            {"name": "冒烟-Ping", "address": "127.0.0.1", "check_type": "ping", "interval": 5, "enabled": True},
            {"name": "冒烟-TCP", "address": f"127.0.0.1:{port}", "check_type": "tcp", "interval": 5, "enabled": True},
            {"name": "冒烟-HTTP", "address": f"http://127.0.0.1:{port}/api/health", "check_type": "http",
             "http_expected_text": "ok", "interval": 5, "enabled": True},
        ]
        (config_dir / "settings.json").write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
        (config_dir / "targets.json").write_text(json.dumps(targets, ensure_ascii=False), encoding="utf-8")

        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # Own runtime folder: own runtime.json and (Linux) own single-instance lock,
        # so a running real copy neither blocks nor sees this one.
        private = workdir / "runtime"
        private.mkdir(mode=0o700)
        if sys.platform == "win32":
            env["LOCALAPPDATA"] = str(private)
            runtime_json = private / "NetworkMonitor" / "runtime" / "runtime.json"
        else:
            env["XDG_RUNTIME_DIR"] = str(private)
            runtime_json = private / "network-monitor" / "runtime.json"
        out_log = (runner.report_dir / "smoke-app-output.log").open("w", encoding="utf-8")
        # --autostart: the daemon alone, no window (the window is --with-e2e's job).
        process = subprocess.Popen(
            [sys.executable, "-m", "app.main", "--autostart"], cwd=workdir, env=env,
            stdout=out_log, stderr=subprocess.STDOUT,
        )

        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + wait_seconds
        health_ok = False
        statuses: dict[str, str] = {}
        while time.monotonic() < deadline:
            if process.poll() is not None:
                return "FAIL", f"程序提前退出（退出码 {process.returncode}），详见 smoke-app-output.log"
            try:
                health = _get_json(f"{base}/api/health")
                health_ok = isinstance(health, dict) and health.get("status") == "ok"
                rows = _get_json(f"{base}/api/targets")
                statuses = {str(row.get("name")): str(row.get("status")) for row in rows}  # type: ignore[union-attr]
                if len(statuses) == len(targets) and all(v == "up" for v in statuses.values()):
                    break
            except Exception:
                pass  # not listening yet
            time.sleep(1)

        problems = _local_checks(runtime_json)
        if not health_ok:
            problems.append("局域网只读服务 /api/health 没有响应")
        not_up = {name: status for name, status in statuses.items() if status != "up"}
        if len(statuses) != len(targets) or not_up:
            problems.append(f"{wait_seconds:.0f} 秒内未全部变为正常：{not_up or statuses or '无数据'}")

        if sys.platform != "win32":
            process.terminate()  # SIGTERM: the daemon must shut down cleanly
            try:
                code = process.wait(timeout=20)
                if code != 0:
                    problems.append(f"收到 SIGTERM 后退出码为 {code}")
                if runtime_json.exists():
                    problems.append("退出后 runtime.json 未清理")
            except subprocess.TimeoutExpired:
                problems.append("收到 SIGTERM 后 20 秒内未退出")

        log_file = workdir / "logs" / "monitor.log"
        log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
        (runner.report_dir / "smoke-monitor.log").write_text(log_text, encoding="utf-8")
        unexpected = [
            line for line in log_text.splitlines()
            if (" ERROR " in line or " CRITICAL " in line) and not any(k in line for k in KNOWN_LOG_ERRORS)
        ]
        if unexpected:
            problems.append(f"日志中有 {len(unexpected)} 条意外错误，首条：{unexpected[0][:120]}")
        if problems:
            return "FAIL", "；".join(problems) + "（详见 smoke-*.log）"
        return "PASS", ("守护进程启动正常；本机服务、唤醒令牌事件流与会话保护正常；Ping / TCP / HTTP 三个自检目标"
                        "经检测、入库、只读接口全部为正常；SIGTERM 干净退出；日志无意外错误")
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if out_log is not None:
            out_log.close()
        shutil.rmtree(workdir, ignore_errors=True)


def stage_build(runner: Runner) -> tuple[str, str]:
    if importlib.util.find_spec("PyInstaller") is None:
        return "FAIL", "未安装 PyInstaller（执行 pip install -r requirements.txt）"
    if not (ROOT / "app" / "web_static" / "index.html").exists():
        return "FAIL", "缺少 app/web_static（先通过前端检查或执行 npm run build）"
    build_dir = Path(tempfile.mkdtemp(prefix="nm-build-"))
    suffix = ".exe" if sys.platform == "win32" else ""
    try:
        notes = []
        for spec, exe in (("build.spec", Path("NetworkMonitor") / f"NetworkMonitor{suffix}"),
                          ("build_portable.spec", Path(f"NetworkMonitor-portable{suffix}"))):
            code, _output = runner.command(
                f"build-{spec}.log",
                [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--distpath", str(build_dir / "dist"),
                 "--workpath", str(build_dir / "work"), spec],
                timeout=1800,
            )
            target = build_dir / "dist" / exe
            if code != 0 or not target.exists():
                return "FAIL", f"PyInstaller {spec} 打包失败，详见 build-{spec}.log"
            notes.append(f"{exe.name} {target.stat().st_size / 1024 / 1024:.1f} MB")
        if sys.platform.startswith("linux"):
            code, output = runner.command(
                "glibc-floor.log",
                [sys.executable, "scripts/check_glibc_floor.py", "--max-glibc", "2.28", str(build_dir / "dist" / "NetworkMonitor")],
                timeout=600,
            )
            notes.append("glibc 下限 2.28 符合" if code == 0 else
                         "本机构建超出 glibc 2.28（发布版须在 manylinux_2_28 容器中构建，见 glibc-floor.log）")
        return "PASS", "打包成功：" + "，".join(notes) + "（临时产物已删除）"
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


def stage_window_e2e(runner: Runner) -> tuple[str, str]:
    code, output = runner.command(
        "window-gate.log", [*runner.gui_prefix, sys.executable, "-m", "app.main", "--window-gate", "--browser"], timeout=180,
    )
    if code == 0 and "WINDOW_GATE_OK" in output:
        return "PASS", "浏览器应用窗口完成引导、会话、CSRF 校验与刷新保持登录"
    return "FAIL", "窗口门禁未通过（需要图形显示与 Chrome/Edge/Chromium），详见 window-gate.log"


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行网哨项目的全部检查")
    parser.add_argument("--no-smoke", action="store_true", help="跳过端到端冒烟测试")
    parser.add_argument("--with-build", action="store_true", help="额外执行 PyInstaller 安装版与便携版打包检查（较慢）")
    parser.add_argument("--with-e2e", action="store_true", help="额外打开真实界面窗口执行窗口门禁（需要图形显示与浏览器）")
    parser.add_argument("--smoke-wait", type=float, default=60.0, help="冒烟测试等待目标变为正常的秒数（默认 60）")
    args = parser.parse_args(argv)

    report_dir = ROOT / "test-reports" / datetime.now().strftime("%Y%m%d-%H%M%S")
    report_dir.mkdir(parents=True, exist_ok=True)
    runner = Runner(report_dir)
    print(f"项目目录：{ROOT}\n日志目录：{report_dir}")

    env_result = runner.run("1. 环境检查", lambda: stage_environment(runner))
    runner.run("2. 语法编译", lambda: stage_compile(runner))
    runner.run("3. 静态检查", lambda: stage_lint(runner))
    runner.run("4. 前端检查", lambda: stage_frontend(runner))
    if env_result.status == "FAIL":
        for name in ("5. 单元测试", "6. 冒烟测试"):
            runner.results.append(StageResult(name, "SKIP", 0.0, "环境检查未通过"))
    else:
        runner.run("5. 单元测试", lambda: stage_unit_tests(runner))
        if args.no_smoke:
            runner.results.append(StageResult("6. 冒烟测试", "SKIP", 0.0, "已指定 --no-smoke"))
        else:
            runner.run("6. 冒烟测试", lambda: stage_smoke(runner, args.smoke_wait))
    if args.with_build:
        runner.run("7. 打包检查", lambda: stage_build(runner))
    if args.with_e2e:
        runner.run("8. 窗口端到端", lambda: stage_window_e2e(runner))

    width = max(len(r.name) for r in runner.results)
    print("\n" + "=" * 72 + "\n检查汇总\n" + "-" * 72)
    for result in runner.results:
        print(f"{result.name.ljust(width)}  {result.status:<4}  {result.seconds:6.1f}s  {result.detail}")
    failed = [r for r in runner.results if r.status == "FAIL"]
    print("-" * 72)
    print(f"结果：{'全部通过' if not failed else f'{len(failed)} 项失败'}（日志：{report_dir}）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
