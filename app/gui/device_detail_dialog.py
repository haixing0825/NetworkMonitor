"""Unified device detail center: multi-metric charts, SNMP ports/critical toggle, and ops notes."""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable

from app.core import snmp_check
from app.core.assets import validate_warranty_date, warranty_days_left
from app.core.snmp_check import parse_critical_ports
from app.utils.database import MonitorDatabase, downsample_history, extract_status_transitions

METRIC_OPTIONS = (
    ("latency", "延迟 (ms)", "#38BDF8", "ms"),
    ("cpu", "CPU 使用率 (%)", "#10B981", "%"),
    ("mem", "内存使用率 (%)", "#A78BFA", "%"),
    ("temp", "设备温度 (℃)", "#F59E0B", "℃"),
)


class DeviceDetailDialog(tk.Toplevel):
    """All-in-one detail view consolidating history curves, SNMP live state, and ops notes."""

    def __init__(
        self,
        parent: tk.Misc,
        target: dict[str, Any],
        database: MonitorDatabase,
        *,
        on_update_target: Callable[[dict[str, Any]], None],
        on_check_now: Callable[[str], None] | None = None,
        on_ping: Callable[[], None] | None = None,
        on_tracert: Callable[[], None] | None = None,
        on_port_test: Callable[[], None] | None = None,
        on_ssh: Callable[[], None] | None = None,
        on_rdp: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.target = target.copy()
        self.database = database
        self._on_update_target = on_update_target
        self._on_check_now = on_check_now
        self._on_ping = on_ping
        self._on_tracert = on_tracert
        self._on_port_test = on_port_test
        self._on_ssh = on_ssh
        self._on_rdp = on_rdp

        self._records: list[dict[str, Any]] = []
        self._hours_var = tk.IntVar(value=24)
        self._metric_var = tk.StringVar(value="latency")
        self._snmp_loading = False
        self._critical_set = set(parse_critical_ports(self.target.get("snmp_critical_ports", "")))
        self._interfaces: list[dict[str, Any]] = []

        self.title(f"设备详情中心 · {self.target.get('name', '')}")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(780, 560)
        self.geometry("860x620")
        self._build_widgets()
        self._load_history()
        if str(self.target.get("check_type", "")).lower() == "snmp":
            self._refresh_snmp()

    def _build_widgets(self) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        # Header card with quick troubleshooting buttons
        header = ttk.Frame(body)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(0, weight=1)
        info_col = ttk.Frame(header)
        info_col.grid(row=0, column=0, sticky="w")
        ttk.Label(
            info_col, text=str(self.target.get("name", "-")), font=("Microsoft YaHei UI", 14, "bold"),
        ).pack(anchor="w")
        parent_str = f" · 上游：{self.target['parent']}" if self.target.get("parent") else ""
        asset_bits = [
            f"资产：{self.target['asset_tag']}" if self.target.get("asset_tag") else "",
            f"位置：{self.target['location']}" if self.target.get("location") else "",
            f"负责人：{self.target['owner']}" if self.target.get("owner") else "",
        ]
        asset_suffix = (" · " + " / ".join(bit for bit in asset_bits if bit)) if any(asset_bits) else ""
        meta = f"{self.target.get('address', '-')} · {str(self.target.get('check_type', '')).upper()} · 分组：{self.target.get('group', '默认')}{parent_str}{asset_suffix}"
        ttk.Label(info_col, text=meta, foreground="#68778C").pack(anchor="w", pady=(2, 0))

        btn_bar = ttk.Frame(header)
        btn_bar.grid(row=0, column=1, sticky="e")
        if self._on_check_now:
            ttk.Button(btn_bar, text="立即检测", command=lambda: self._on_check_now(self.target["name"]), style="Primary.TButton").pack(side=tk.LEFT)
        if self._on_ping:
            ttk.Button(btn_bar, text="Ping", command=self._on_ping, style="Secondary.TButton").pack(side=tk.LEFT, padx=(6, 0))
        if self._on_tracert:
            ttk.Button(btn_bar, text="路由", command=self._on_tracert, style="Secondary.TButton").pack(side=tk.LEFT, padx=(6, 0))
        if self._on_port_test:
            ttk.Button(btn_bar, text="端口", command=self._on_port_test, style="Secondary.TButton").pack(side=tk.LEFT, padx=(6, 0))
        if self._on_ssh:
            ttk.Button(btn_bar, text="SSH", command=self._on_ssh, style="Secondary.TButton").pack(side=tk.LEFT, padx=(6, 0))
        if self._on_rdp:
            ttk.Button(btn_bar, text="RDP", command=self._on_rdp, style="Secondary.TButton").pack(side=tk.LEFT, padx=(6, 0))

        self.notebook = ttk.Notebook(body)
        self.notebook.grid(row=1, column=0, sticky="nsew")

        self._build_trend_tab()
        self._build_snmp_tab()
        self._build_notes_tab()

    def _build_trend_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=3)
        tab.rowconfigure(2, weight=2)
        self.notebook.add(tab, text="历史曲线与故障时间线")

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.summary_var = tk.StringVar(value="正在加载...")
        ttk.Label(bar, textvariable=self.summary_var, font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)

        controls = ttk.Frame(bar)
        controls.pack(side=tk.RIGHT)
        for key, label, _color, _unit in METRIC_OPTIONS:
            ttk.Radiobutton(
                controls, text=label.split(" ")[0], value=key, variable=self._metric_var, command=self._draw_chart,
            ).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Separator(controls, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        for hrs, label in ((1, "1h"), (6, "6h"), (24, "24h")):
            ttk.Radiobutton(
                controls, text=label, value=hrs, variable=self._hours_var, command=self._load_history,
            ).pack(side=tk.LEFT, padx=(3, 0))

        self.canvas = tk.Canvas(tab, background="#0F172A", highlightthickness=0, height=220)
        self.canvas.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        self.canvas.bind("<Configure>", lambda _e: self._draw_chart())

        events_box = ttk.LabelFrame(tab, text="状态跳变时间线（最新在前）", padding=6)
        events_box.grid(row=2, column=0, sticky="nsew")
        events_box.columnconfigure(0, weight=1)
        events_box.rowconfigure(0, weight=1)
        self.event_tree = ttk.Treeview(
            events_box, columns=("time", "change", "duration", "error"), show="headings", height=5,
        )
        for key, title, width in (
            ("time", "发生时间", 148), ("change", "状态变化", 120), ("duration", "前状态持续", 96), ("error", "说明 / 错误", 340),
        ):
            self.event_tree.heading(key, text=title)
            self.event_tree.column(key, width=width, anchor=tk.CENTER if key in {"change", "duration"} else tk.W)
        sb = ttk.Scrollbar(events_box, orient=tk.VERTICAL, command=self.event_tree.yview)
        self.event_tree.configure(yscrollcommand=sb.set)
        self.event_tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.event_tree.tag_configure("down", foreground="#D14343")
        self.event_tree.tag_configure("up", foreground="#16854B")

    def _build_snmp_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        self.notebook.add(tab, text="SNMP 实时端口与资源")

        top = ttk.Frame(tab)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.snmp_status_var = tk.StringVar(
            value="正在采集实时 SNMP 状态..." if str(self.target.get("check_type", "")).lower() == "snmp" else "当前目标不是 SNMP 类型"
        )
        ttk.Label(top, textvariable=self.snmp_status_var, font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        self.snmp_refresh_btn = ttk.Button(top, text="实时刷新 & 测带宽", command=self._refresh_snmp, style="Primary.TButton")
        self.snmp_refresh_btn.pack(side=tk.RIGHT)
        if str(self.target.get("check_type", "")).lower() != "snmp":
            self.snmp_refresh_btn.configure(state=tk.DISABLED)

        self.snmp_meta_var = tk.StringVar(value="-")
        ttk.Label(tab, textvariable=self.snmp_meta_var, foreground="#68778C", wraplength=780, justify=tk.LEFT).grid(
            row=1, column=0, sticky="w", pady=(0, 8),
        )

        sub_nb = ttk.Notebook(tab)
        sub_nb.grid(row=2, column=0, sticky="nsew")

        if_tab = ttk.Frame(sub_nb, padding=6)
        if_tab.columnconfigure(0, weight=1)
        if_tab.rowconfigure(1, weight=1)
        if_hint = ttk.Frame(if_tab)
        if_hint.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(if_hint, text="提示：选中端口点击「切换关键端口」可精准监控核心上联口 Down 告警", foreground="#68778C").pack(side=tk.LEFT)
        ttk.Button(if_hint, text="切换关键端口", command=self._toggle_selected_critical_port, style="Secondary.TButton").pack(side=tk.RIGHT)

        self.if_tree = ttk.Treeview(
            if_tab, columns=("crit", "index", "name", "speed", "oper", "in_rate", "out_rate", "errors", "discards"), show="headings",
        )
        for key, title, width in (
            ("crit", "关键口", 54), ("index", "索引", 44), ("name", "端口名称", 190), ("speed", "速率", 60),
            ("oper", "状态", 62), ("in_rate", "入带宽", 76), ("out_rate", "出带宽", 76), ("errors", "错包", 58), ("discards", "丢包", 58),
        ):
            self.if_tree.heading(key, text=title)
            self.if_tree.column(key, width=width, anchor=tk.CENTER if key != "name" else tk.W)
        if_sb = ttk.Scrollbar(if_tab, orient=tk.VERTICAL, command=self.if_tree.yview)
        self.if_tree.configure(yscrollcommand=if_sb.set)
        self.if_tree.grid(row=1, column=0, sticky="nsew")
        if_sb.grid(row=1, column=1, sticky="ns")
        self.if_tree.tag_configure("up", foreground="#16854B")
        self.if_tree.tag_configure("down", foreground="#68778C")
        self.if_tree.tag_configure("warn", foreground="#D97706")
        self.if_tree.tag_configure("crit_down", foreground="#D14343")
        sub_nb.add(if_tab, text="网络端口（带宽 / 错丢包）")

        hw_tab = ttk.Frame(sub_nb, padding=6)
        hw_tab.columnconfigure(0, weight=1)
        hw_tab.rowconfigure(1, weight=1)
        self.hw_summary_var = tk.StringVar(value="风扇 / 电源 / 光模块 DDM：等待采集")
        ttk.Label(hw_tab, textvariable=self.hw_summary_var, font=("Microsoft YaHei UI", 9, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6),
        )
        self.ddm_tree = ttk.Treeview(hw_tab, columns=("port", "rx", "tx", "state"), show="headings")
        for key, title, width in (
            ("port", "光模块 / 接口", 240), ("rx", "收光功率 (dBm)", 130), ("tx", "发光功率 (dBm)", 130), ("state", "光衰状态", 120),
        ):
            self.ddm_tree.heading(key, text=title)
            self.ddm_tree.column(key, width=width, anchor=tk.CENTER if key != "port" else tk.W)
        ddm_sb = ttk.Scrollbar(hw_tab, orient=tk.VERTICAL, command=self.ddm_tree.yview)
        self.ddm_tree.configure(yscrollcommand=ddm_sb.set)
        self.ddm_tree.grid(row=1, column=0, sticky="nsew")
        ddm_sb.grid(row=1, column=1, sticky="ns")
        self.ddm_tree.tag_configure("ok", foreground="#16854B")
        self.ddm_tree.tag_configure("low", foreground="#D14343")
        sub_nb.add(hw_tab, text="硬件健康与光模块 DDM")

        disk_tab = ttk.Frame(sub_nb, padding=6)
        disk_tab.columnconfigure(0, weight=1)
        disk_tab.rowconfigure(0, weight=1)
        self.disk_tree = ttk.Treeview(disk_tab, columns=("name", "used", "total", "percent"), show="headings")
        for key, title, width in (
            ("name", "挂载点 / 磁盘", 320), ("used", "已用 (GB)", 100), ("total", "总容量 (GB)", 100), ("percent", "使用率", 90),
        ):
            self.disk_tree.heading(key, text=title)
            self.disk_tree.column(key, width=width, anchor=tk.CENTER if key != "name" else tk.W)
        disk_sb = ttk.Scrollbar(disk_tab, orient=tk.VERTICAL, command=self.disk_tree.yview)
        self.disk_tree.configure(yscrollcommand=disk_sb.set)
        self.disk_tree.grid(row=0, column=0, sticky="nsew")
        disk_sb.grid(row=0, column=1, sticky="ns")
        sub_nb.add(disk_tab, text="磁盘分区")

    def _build_notes_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=12)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        self.notebook.add(tab, text="资产台账与运维备注")

        asset_box = ttk.LabelFrame(tab, text="设备资产台账（可选）", padding=10)
        asset_box.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        asset_box.columnconfigure(1, weight=1)
        asset_box.columnconfigure(3, weight=1)

        self.asset_tag_var = tk.StringVar(value=str(self.target.get("asset_tag", "")))
        self.location_var = tk.StringVar(value=str(self.target.get("location", "")))
        self.owner_var = tk.StringVar(value=str(self.target.get("owner", "")))
        self.warranty_var = tk.StringVar(value=str(self.target.get("warranty_until", "")))

        ttk.Label(asset_box, text="资产编号").grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(asset_box, textvariable=self.asset_tag_var).grid(row=0, column=1, sticky="ew", padx=(0, 14), pady=4)
        ttk.Label(asset_box, text="机房/机柜/U位").grid(row=0, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(asset_box, textvariable=self.location_var).grid(row=0, column=3, sticky="ew", pady=4)

        ttk.Label(asset_box, text="负责人/联系").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(asset_box, textvariable=self.owner_var).grid(row=1, column=1, sticky="ew", padx=(0, 14), pady=4)
        ttk.Label(asset_box, text="维保到期(YYYY-MM-DD)").grid(row=1, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(asset_box, textvariable=self.warranty_var).grid(row=1, column=3, sticky="ew", pady=4)

        days = warranty_days_left(self.target.get("warranty_until"))
        if days is not None:
            w_text = f"维保状态：已过保 {abs(days)} 天" if days < 0 else f"维保状态：剩余 {days} 天"
            w_color = "#D14343" if days <= 30 else "#16854B"
            ttk.Label(asset_box, text=w_text, foreground=w_color).grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))

        ttk.Label(
            tab, text="运维备注（记录管理入口、上联口信息或排障经验，保存后支持在主列表搜索）：",
            foreground="#68778C",
        ).grid(row=1, column=0, sticky="w", pady=(0, 6))
        self.notes_text = tk.Text(tab, height=10, wrap=tk.WORD)
        self.notes_text.grid(row=2, column=0, sticky="nsew")
        self.notes_text.insert("1.0", str(self.target.get("notes", "")))
        btn_row = ttk.Frame(tab)
        btn_row.grid(row=3, column=0, sticky="e", pady=(10, 0))
        ttk.Button(btn_row, text="保存档案与备注", command=self._save_notes, style="Primary.TButton").pack(side=tk.RIGHT)

    def _save_notes(self) -> None:
        try:
            warranty = validate_warranty_date(self.warranty_var.get())
        except ValueError as error:
            messagebox.showerror("日期格式错误", str(error), parent=self)
            return
        self.target["asset_tag"] = self.asset_tag_var.get().strip()
        self.target["location"] = self.location_var.get().strip()
        self.target["owner"] = self.owner_var.get().strip()
        self.target["warranty_until"] = warranty
        self.target["notes"] = self.notes_text.get("1.0", tk.END).strip()
        self._on_update_target(self.target.copy())
        messagebox.showinfo("已保存", "设备资产档案与运维备注已保存。", parent=self)

    def _load_history(self) -> None:
        hours = self._hours_var.get()
        try:
            self._records = self.database.get_target_history(self.target, hours=hours, limit=None)
        except Exception as error:
            self.summary_var.set(f"读取历史失败：{error}")
            self._records = []
            self._chart_records = []
            return
        self._chart_records = downsample_history(self._records)
        total = len(self._records)
        up = sum(1 for r in self._records if r["status"] == "up")
        down = sum(1 for r in self._records if r["status"] == "down")
        lats = [float(r["latency"]) for r in self._records if r.get("latency") is not None]
        if not total:
            self.summary_var.set(f"近 {hours} 小时暂无历史采样")
        else:
            avg_lat = f"{sum(lats) / len(lats):.1f}ms" if lats else "-"
            self.summary_var.set(f"采样 {total} 次 · 可用率 {up / total * 100:.1f}% · 异常 {down} 次 · 平均延迟 {avg_lat}")
        self._draw_chart()
        self.event_tree.delete(*self.event_tree.get_children())
        labels = {"up": "正常", "down": "异常", "unknown": "未知"}
        for ev in extract_status_transitions(self._records)[:40]:
            change_txt = f"{labels.get(ev['from_status'], ev['from_status'])} → {labels.get(ev['to_status'], ev['to_status'])}"
            tag = "down" if ev["to_status"] == "down" else "up"
            self.event_tree.insert("", tk.END, values=(ev["time"], change_txt, ev["duration"], ev["error_msg"]), tags=(tag,))

    def _draw_chart(self) -> None:
        records = getattr(self, "_chart_records", self._records)
        if not self.canvas.winfo_exists():
            return
        c = self.canvas
        c.delete("all")
        w, h = max(240, c.winfo_width()), max(140, c.winfo_height())
        if not records:
            c.create_text(w / 2, h / 2, text="暂无历史采样数据", fill="#94A3B8", font=("Microsoft YaHei UI", 10))
            return

        metric_key = self._metric_var.get()
        _, metric_label, line_color, unit = next((m for m in METRIC_OPTIONS if m[0] == metric_key), METRIC_OPTIONS[0])

        values: list[float | None] = []
        for rec in records:
            if rec["status"] == "down":
                values.append(None)
            elif metric_key == "latency":
                values.append(float(rec["latency"]) if rec.get("latency") is not None else None)
            else:
                m = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else {}
                val = m.get(metric_key)
                values.append(float(val) if val is not None else None)

        valid = [v for v in values if v is not None]
        if not valid:
            c.create_text(w / 2, h / 2, text=f"所选时间范围内暂无「{metric_label}」数据", fill="#94A3B8", font=("Microsoft YaHei UI", 10))
            return

        pad_l, pad_r, pad_t, pad_b = 54, 18, 20, 28
        plot_w = max(40, w - pad_l - pad_r)
        plot_h = max(40, h - pad_t - pad_b)
        y_top = 100.0 if metric_key in ("cpu", "mem") else max(5.0, max(valid) * 1.15)

        for i in range(4):
            y = pad_t + plot_h * (i / 3)
            val = y_top * (1 - i / 3)
            c.create_line(pad_l, y, w - pad_r, y, fill="#1E293B", dash=(3, 3))
            c.create_text(pad_l - 6, y, anchor="e", text=f"{val:.0f}{unit}", fill="#94A3B8", font=("Segoe UI", 8))

        n = len(records)
        step_x = plot_w / max(1, n - 1)
        prev_pt: tuple[float, float] | None = None
        for idx, val in enumerate(values):
            x = pad_l + idx * step_x
            if records[idx]["status"] == "down":
                c.create_oval(x - 3, pad_t + plot_h - 6, x + 3, pad_t + plot_h, fill="#F43F5E", outline="")
                prev_pt = None
                continue
            if val is None:
                prev_pt = None
                continue
            y = pad_t + plot_h * (1.0 - min(1.0, max(0.0, val) / y_top))
            if prev_pt is not None:
                c.create_line(prev_pt[0], prev_pt[1], x, y, fill=line_color, width=2)
            prev_pt = (x, y)

        first_t = str(records[0].get("check_time", "")).replace("T", " ")[-8:]
        last_t = str(records[-1].get("check_time", "")).replace("T", " ")[-8:]
        c.create_text(pad_l, h - 10, anchor="w", text=first_t, fill="#64748B", font=("Segoe UI", 8))
        c.create_text(w - pad_r, h - 10, anchor="e", text=last_t, fill="#64748B", font=("Segoe UI", 8))

    def _refresh_snmp(self) -> None:
        if self._snmp_loading or str(self.target.get("check_type", "")).lower() != "snmp":
            return
        self._snmp_loading = True
        self.snmp_refresh_btn.configure(state=tk.DISABLED)
        self.snmp_status_var.set("正在通过 SNMP 实时采集（含端口带宽采样）...")

        def worker() -> None:
            data = snmp_check.inspect_device(
                str(self.target.get("address", "")),
                port=int(self.target.get("snmp_port", 161)),
                version=str(self.target.get("snmp_version", "v2c")),
                community=str(self.target.get("snmp_community", "public")),
                device_role=str(self.target.get("device_role", "other")),
                v3_user=str(self.target.get("snmp_v3_user", "")),
                v3_auth_proto=str(self.target.get("snmp_v3_auth_proto", "SHA")),
                v3_auth_key=str(self.target.get("snmp_v3_auth_key", "")),
                v3_priv_proto=str(self.target.get("snmp_v3_priv_proto", "AES")),
                v3_priv_key=str(self.target.get("snmp_v3_priv_key", "")),
            )
            try:
                self.after(0, lambda: self._render_snmp(data))
            except tk.TclError:
                pass

        threading.Thread(target=worker, name="detail-snmp", daemon=True).start()

    def _render_snmp(self, data: dict[str, Any]) -> None:
        self._snmp_loading = False
        try:
            self.snmp_refresh_btn.configure(state=tk.NORMAL)
        except tk.TclError:
            return
        if not data.get("ok"):
            self.snmp_status_var.set(f"SNMP 采集失败：{data.get('error_msg', '未知错误')}")
            return
        parts = [f"厂商：{data.get('vendor_label', '-')}", f"设备名：{data.get('sys_name') or '-'}", f"运行时长：{data.get('uptime', '-')}"]
        if data.get("cpu_percent") is not None:
            parts.append(f"CPU {float(data['cpu_percent']):.0f}%")
        if data.get("mem_percent") is not None:
            parts.append(f"内存 {float(data['mem_percent']):.0f}%")
        if data.get("temp_c") is not None:
            parts.append(f"温度 {float(data['temp_c']):.0f}℃")
        self.snmp_status_var.set(" · ".join(parts))
        self.snmp_meta_var.set(f"系统描述：{data.get('sys_descr') or '-'}")

        self._interfaces = list(data.get("interfaces", []))
        self._render_interface_rows()

        fan = data.get("fan_status")
        psu = data.get("psu_status")
        hw_parts: list[str] = []
        if fan:
            hw_parts.append(f"风扇：{fan['ok']}/{fan['total']} 正常" + (f"（异常 {fan['fault_count']}）" if fan["fault_count"] else ""))
        else:
            hw_parts.append("风扇：设备未上报")
        if psu:
            hw_parts.append(f"电源：{psu['ok']}/{psu['total']} 正常" + (f"（异常 {psu['fault_count']}）" if psu["fault_count"] else ""))
        else:
            hw_parts.append("电源：设备未上报")
        ddm_channels = list(data.get("optical_ddm", []))
        hw_parts.append(f"光模块 DDM：{len(ddm_channels)} 个通道" if ddm_channels else "光模块 DDM：无数据/不支持")
        self.hw_summary_var.set(" · ".join(hw_parts))

        self.ddm_tree.delete(*self.ddm_tree.get_children())
        for ch in ddm_channels:
            rx_s = "-" if ch.get("rx_dbm") is None else f"{float(ch['rx_dbm']):.2f}"
            tx_s = "-" if ch.get("tx_dbm") is None else f"{float(ch['tx_dbm']):.2f}"
            is_low = bool(ch.get("low_rx"))
            self.ddm_tree.insert(
                "", tk.END,
                values=(ch["name"], rx_s, tx_s, "⚠ 低光功率" if is_low else "正常"),
                tags=("low" if is_low else "ok",),
            )

        self.disk_tree.delete(*self.disk_tree.get_children())
        for disk in data.get("disks", []):
            self.disk_tree.insert("", tk.END, values=(
                disk["name"],
                "-" if disk.get("used_gb") is None else f"{disk['used_gb']:.1f}",
                "-" if disk.get("total_gb") is None else f"{disk['total_gb']:.1f}",
                f"{float(disk.get('percent', 0)):.1f}%",
            ))

    def _render_interface_rows(self) -> None:
        self.if_tree.delete(*self.if_tree.get_children())
        crit_lower = {p.lower() for p in self._critical_set}
        for iface in self._interfaces:
            name = str(iface["name"])
            is_crit = name.lower() in crit_lower
            in_r = "-" if iface.get("in_mbps") is None else f"{iface['in_mbps']:.2f}M"
            out_r = "-" if iface.get("out_mbps") is None else f"{iface['out_mbps']:.2f}M"
            oper_up = iface.get("oper_code") == 1
            errs = int(iface.get("errors", 0) or 0)
            discs = int(iface.get("discards", 0) or 0)
            if is_crit and not oper_up:
                tag = "crit_down"
            elif oper_up and (errs > 0 or discs > 0):
                tag = "warn"
            else:
                tag = "up" if oper_up else "down"
            self.if_tree.insert("", tk.END, iid=name, values=(
                "★" if is_crit else "", iface["index"], name, iface["speed"], iface["oper_status"], in_r, out_r, errs, discs,
            ), tags=(tag,))

    def _toggle_selected_critical_port(self) -> None:
        sel = self.if_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在下方端口列表中选择一个端口。", parent=self)
            return
        port_name = sel[0]
        matched = next((p for p in self._critical_set if p.lower() == port_name.lower()), None)
        if matched is not None:
            self._critical_set.remove(matched)
        else:
            self._critical_set.add(port_name)
        self.target["snmp_critical_ports"] = ", ".join(sorted(self._critical_set))
        self._on_update_target(self.target.copy())
        self._render_interface_rows()
