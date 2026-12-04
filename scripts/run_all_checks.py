"""Run every check for the project and print one summary.

Usage (from the project root, with the project's Python environment):

    python scripts/run_all_checks.py                # all default stages
    python scripts/run_all_checks.py --no-smoke     # skip the end-to-end app run
    python scripts/run_all_checks.py --with-build   # also build the PyInstaller exe

Stages:
  1. 环境检查   Python >= 3.10, dependencies, tkinter, a display (Linux: xvfb-run)
  2. 语法编译   every .py file under app/, tests/, scripts/
  3. 静态检查   ruff (F, B, E9, PLE) — skipped with a hint if ruff is not installed
  4. 单元测试   the whole tests/ suite
  5. 冒烟测试   starts the real app from a throw-away copy with its own config,
                monitors ping/TCP/HTTP targets that point at the app itself, and
                waits until all of them are reported "up" through the web API
  6. 打包检查   (only with --with-build) PyInstaller build.spec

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
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_MODULES = ("requests", "pystray", "PIL", "pysnmp", "pyasn1", "paramiko", "cryptography")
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


def stage_smoke(runner: Runner, wait_seconds: float) -> tuple[str, str]:
    """Start the real app in a throw-away folder and check it end to end."""
    workdir = Path(tempfile.mkdtemp(prefix="nm-smoke-"))
    process = None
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
        # The targets point at the app's own web server, so every checker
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
        if sys.platform.startswith("linux"):
            # Own single-instance lock, so a running real copy does not block us.
            runtime_dir = workdir / "runtime"
            runtime_dir.mkdir(mode=0o700)
            env["XDG_RUNTIME_DIR"] = str(runtime_dir)
        out_log = (runner.report_dir / "smoke-app-output.log").open("w", encoding="utf-8")
        process = subprocess.Popen(
            [*runner.gui_prefix, sys.executable, "-m", "app.main"], cwd=workdir, env=env,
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

        log_file = workdir / "logs" / "monitor.log"
        log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
        (runner.report_dir / "smoke-monitor.log").write_text(log_text, encoding="utf-8")
        unexpected = [
            line for line in log_text.splitlines()
            if (" ERROR " in line or " CRITICAL " in line) and not any(k in line for k in KNOWN_LOG_ERRORS)
        ]

        problems = []
        if not health_ok:
            problems.append("Web 接口 /api/health 没有响应")
        not_up = {name: status for name, status in statuses.items() if status != "up"}
        if len(statuses) != len(targets) or not_up:
            problems.append(f"{wait_seconds:.0f} 秒内未全部变为正常：{not_up or statuses or '无数据'}")
        if unexpected:
            problems.append(f"日志中有 {len(unexpected)} 条意外错误，首条：{unexpected[0][:120]}")
        if problems:
            return "FAIL", "；".join(problems) + "（详见 smoke-*.log）"
        return "PASS", "程序启动正常；Ping / TCP / HTTP 三个目标经检测、入库、Web 接口全部为正常；日志无意外错误"
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        shutil.rmtree(workdir, ignore_errors=True)


def stage_build(runner: Runner) -> tuple[str, str]:
    if importlib.util.find_spec("PyInstaller") is None:
        return "FAIL", "未安装 PyInstaller（执行 pip install -r requirements.txt）"
    build_dir = Path(tempfile.mkdtemp(prefix="nm-build-"))
    try:
        code, _output = runner.command(
            "build.log",
            [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--distpath", str(build_dir / "dist"),
             "--workpath", str(build_dir / "work"), "build.spec"],
            timeout=1800,
        )
        exe = build_dir / "dist" / ("NetworkMonitor.exe" if sys.platform == "win32" else "NetworkMonitor")
        if code != 0 or not exe.exists():
            return "FAIL", "PyInstaller 打包失败，详见 build.log"
        return "PASS", f"打包成功，大小 {exe.stat().st_size / 1024 / 1024:.1f} MB（临时产物已删除）"
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行网哨项目的全部检查")
    parser.add_argument("--no-smoke", action="store_true", help="跳过端到端冒烟测试")
    parser.add_argument("--with-build", action="store_true", help="额外执行 PyInstaller 打包检查（较慢）")
    parser.add_argument("--smoke-wait", type=float, default=60.0, help="冒烟测试等待目标变为正常的秒数（默认 60）")
    args = parser.parse_args(argv)

    report_dir = ROOT / "test-reports" / datetime.now().strftime("%Y%m%d-%H%M%S")
    report_dir.mkdir(parents=True, exist_ok=True)
    runner = Runner(report_dir)
    print(f"项目目录：{ROOT}\n日志目录：{report_dir}")

    env_result = runner.run("1. 环境检查", lambda: stage_environment(runner))
    runner.run("2. 语法编译", lambda: stage_compile(runner))
    runner.run("3. 静态检查", lambda: stage_lint(runner))
    if env_result.status == "FAIL":
        for name in ("4. 单元测试", "5. 冒烟测试"):
            runner.results.append(StageResult(name, "SKIP", 0.0, "环境检查未通过"))
    else:
        runner.run("4. 单元测试", lambda: stage_unit_tests(runner))
        if args.no_smoke:
            runner.results.append(StageResult("5. 冒烟测试", "SKIP", 0.0, "已指定 --no-smoke"))
        else:
            runner.run("5. 冒烟测试", lambda: stage_smoke(runner, args.smoke_wait))
    if args.with_build:
        runner.run("6. 打包检查", lambda: stage_build(runner))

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
