"""Maintenance baseline snapshot comparison and operations report / incident archive dialogs."""
from __future__ import annotations

import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable

from app.core.ops_reports import (
    build_baseline_snapshot,
    build_ops_report_data,
    diff_baseline,
    load_baseline,
    render_html_ops_report,
    save_baseline,
)
from app.utils.database import MonitorDatabase


class BaselineCompareDialog(tk.Toplevel):
    """Capture a pre-maintenance baseline and compare against live post-maintenance state."""

    def __init__(
        self,
        parent: tk.Misc,
        database: MonitorDatabase,
        get_snapshot: Callable[[], dict[str, Any]],
    ) -> None:
        super().__init__(parent)
        self.database = database
        self._get_snapshot = get_snapshot
        self._baseline = load_baseline(database)

        self.title("变更割接 · 基线快照对比")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(700, 480)
        self.geometry("780x540")
        self._build_widgets()
        self._sync_baseline_label()

    def _build_widgets(self) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)

        top = ttk.LabelFrame(body, text="基线操作", padding=10)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.baseline_info_var = tk.StringVar(value="尚未创建基线快照")
        ttk.Label(top, textvariable=self.baseline_info_var, font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        btns = ttk.Frame(top)
        btns.grid(row=0, column=1, sticky="e")
        ttk.Button(btns, text="拍基线快照（维护前）", command=self._capture_baseline, style="Primary.TButton").pack(side=tk.LEFT)
        ttk.Button(btns, text="对比当前状态（维护后）", command=self._run_diff, style="Secondary.TButton").pack(side=tk.LEFT, padx=(8, 0))

        self.summary_var = tk.StringVar(value="使用流程：割接/重启前先点「拍基线快照」，完成后点「对比当前状态」查看差异。")
        ttk.Label(body, textvariable=self.summary_var, foreground="#68778C").grid(row=1, column=0, sticky="w", pady=(10, 8))

        result_box = ttk.Frame(body)
        result_box.grid(row=2, column=0, sticky="nsew")
        result_box.columnconfigure(0, weight=1)
        result_box.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(result_box, columns=("kind", "target", "detail"), show="headings")
        for key, title, width in (("kind", "变化类型", 120), ("target", "目标 / 端口", 220), ("detail", "差异说明", 380)):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor=tk.CENTER if key == "kind" else tk.W)
        sb = ttk.Scrollbar(result_box, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.tag_configure("bad", foreground="#D14343")
        self.tree.tag_configure("good", foreground="#16854B")
        self.tree.tag_configure("warn", foreground="#BD7500")

    def _sync_baseline_label(self) -> None:
        if not self._baseline:
            self.baseline_info_var.set("当前无已保存的基线快照")
            return
        count = len(self._baseline.get("items", {}))
        ts = str(self._baseline.get("created_at", "")).replace("T", " ")
        self.baseline_info_var.set(f"当前基线：{self._baseline.get('label', '')}（{count} 个目标 · {ts}）")

    def _capture_baseline(self) -> None:
        snapshot = self._get_snapshot()
        baseline = build_baseline_snapshot(snapshot)
        save_baseline(self.database, baseline)
        self._baseline = baseline
        self._sync_baseline_label()
        self.tree.delete(*self.tree.get_children())
        self.summary_var.set(f"已拍下基线快照（包含 {len(baseline['items'])} 个目标及交换机端口状态），现在可以进行维护割接。")

    def _run_diff(self) -> None:
        if not self._baseline:
            messagebox.showinfo("提示", "请先点击「拍基线快照」保存维护前状态。", parent=self)
            return
        diff = diff_baseline(self._baseline, self._get_snapshot())
        self.tree.delete(*self.tree.get_children())
        for item in diff["new_failures"]:
            self.tree.insert("", tk.END, values=("⚠ 新增异常", f"{item['name']} ({item['address']})", f"正常 → {item['after']} · {item['error']}"), tags=("bad",))
        for reg in diff["port_regressions"]:
            self.tree.insert("", tk.END, values=("⚠ 端口回退", "交换机端口变化", reg), tags=("bad",))
        for item in diff["still_down"]:
            self.tree.insert("", tk.END, values=("仍异常", f"{item['name']} ({item['address']})", item["error"]), tags=("warn",))
        for item in diff["recovered"]:
            self.tree.insert("", tk.END, values=("✓ 已恢复", f"{item['name']} ({item['address']})", "异常 → 正常"), tags=("good",))
        if not (diff["new_failures"] or diff["port_regressions"] or diff["still_down"] or diff["recovered"]):
            self.tree.insert("", tk.END, values=("✓ 无差异", f"全部 {diff['unchanged_up']} 个正常目标保持一致", "维护前后网络状态完全一致"), tags=("good",))
        self.summary_var.set(
            f"对比完成：新增异常 {len(diff['new_failures'])} · 端口回退 {len(diff['port_regressions'])} · "
            f"仍异常 {len(diff['still_down'])} · 已恢复 {len(diff['recovered'])} · 保持正常 {diff['unchanged_up']}"
        )


class OpsReportDialog(tk.Toplevel):
    """Incident archive manager and printable HTML weekly/monthly operations report exporter."""

    def __init__(self, parent: tk.Misc, database: MonitorDatabase, targets: list[dict[str, Any]]) -> None:
        super().__init__(parent)
        self.database = database
        self.targets = targets
        self._days_var = tk.IntVar(value=30)
        self._report_data: dict[str, Any] = {}

        self.title("故障事件归档与运维月报")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(780, 520)
        self.geometry("860x580")
        self._build_widgets()
        self._reload()

    def _build_widgets(self) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        top = ttk.Frame(body)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.kpi_var = tk.StringVar(value="正在汇总统计...")
        ttk.Label(top, textvariable=self.kpi_var, font=("Microsoft YaHei UI", 10, "bold")).pack(side=tk.LEFT)

        right = ttk.Frame(top)
        right.pack(side=tk.RIGHT)
        ttk.Radiobutton(right, text="近 7 天", value=7, variable=self._days_var, command=self._reload).pack(side=tk.LEFT)
        ttk.Radiobutton(right, text="近 30 天", value=30, variable=self._days_var, command=self._reload).pack(side=tk.LEFT, padx=(6, 12))
        ttk.Button(right, text="导出 HTML 报告", command=self._export_html, style="Primary.TButton").pack(side=tk.LEFT)

        box = ttk.LabelFrame(body, text="自动归档故障事件（双击可填写故障原因与处理结论）", padding=8)
        box.grid(row=1, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        cols = ("name", "started", "recovered", "duration", "error", "resolution")
        self.tree = ttk.Treeview(box, columns=cols, show="headings")
        for key, title, width in (
            ("name", "故障对象", 130), ("started", "开始时间", 140), ("recovered", "恢复时间", 140),
            ("duration", "持续", 74), ("error", "错误信息", 170), ("resolution", "处理结论 / 复盘备注", 190),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor=tk.CENTER if key == "duration" else tk.W)
        sb = ttk.Scrollbar(box, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Double-1>", self._edit_resolution)

    def _reload(self) -> None:
        days = self._days_var.get()
        self._report_data = build_ops_report_data(self.database, self.targets, days=days)
        overall = "--" if self._report_data["overall_availability"] is None else f"{self._report_data['overall_availability']:.2f}%"
        self.kpi_var.set(
            f"近 {days} 天统计 · {self._report_data['total_targets']} 个目标 · 各设备平均可用率 {overall} · 归档故障 {self._report_data['total_incidents']} 起"
        )
        self.tree.delete(*self.tree.get_children())
        self._incident_by_iid: dict[str, dict[str, Any]] = {}
        for idx, inc in enumerate(self._report_data["incidents"]):
            iid = str(idx)
            self._incident_by_iid[iid] = inc
            dur = "未恢复" if inc["duration_minutes"] is None else f"{inc['duration_minutes']} 分"
            self.tree.insert("", tk.END, iid=iid, values=(
                inc["name"], inc["started_at"].replace("T", " "),
                (inc["recovered_at"] or "未恢复").replace("T", " "), dur,
                inc["error_msg"], inc.get("resolution") or "",
            ))

    def _edit_resolution(self, _event: object = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        inc = self._incident_by_iid.get(sel[0])
        if not inc:
            return
        text = simpledialog.askstring(
            "填写处理结论",
            f"目标：{inc['name']}（{inc['started_at'].replace('T', ' ')}）\n请输入故障根因或处理结论：",
            initialvalue=inc.get("resolution", ""),
            parent=self,
        )
        if text is None:
            return
        inc_id = f"{inc['target_key']}|{inc['started_at']}"
        self.database.save_incident_note(inc_id, text)
        self._reload()

    def _export_html(self) -> None:
        days = self._days_var.get()
        dest = filedialog.asksaveasfilename(
            parent=self,
            title="导出运维报告 (HTML)",
            defaultextension=".html",
            filetypes=[("HTML 报告", "*.html")],
            initialfile=f"network_ops_report_{days}d_{datetime.now().strftime('%Y%m%d')}.html",
        )
        if not dest:
            return
        try:
            html_content = render_html_ops_report(self._report_data)
            Path(dest).write_text(html_content, encoding="utf-8")
            if messagebox.askyesno("导出完成", f"报告已保存至：\n{dest}\n\n是否立即在浏览器中打开预览？", parent=self):
                webbrowser.open(Path(dest).as_uri())
        except OSError as error:
            messagebox.showerror("导出失败", str(error), parent=self)
