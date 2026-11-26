"""ARP / MAC endpoint locator troubleshooting dialog."""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable

from app.core.endpoint_locator import locate_endpoint


class EndpointLocatorDialog(tk.Toplevel):
    """Locate an endpoint IP or MAC to its physical access switch port and VLAN."""

    def __init__(
        self,
        parent: tk.Misc,
        targets: list[dict[str, Any]],
        *,
        on_open_switch: Callable[[str], None] | None = None,
        initial_query: str = "",
    ) -> None:
        super().__init__(parent)
        self._targets = [t.copy() for t in targets]
        self._on_open_switch = on_open_switch
        self._scanning = False
        self._last_result: dict[str, Any] | None = None

        self.title("IP / MAC 终端定位工具")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(780, 460)
        self.geometry("860x520")
        self._build_widgets(initial_query)

    def _build_widgets(self, initial_query: str) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)

        search_row = ttk.Frame(body)
        search_row.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(search_row, text="终端 IP 或 MAC").pack(side=tk.LEFT)
        self.query_var = tk.StringVar(value=initial_query)
        entry = ttk.Entry(search_row, textvariable=self.query_var, width=26)
        entry.pack(side=tk.LEFT, padx=(6, 12))
        entry.bind("<Return>", lambda _e: self._run_locate())

        ttk.Label(search_row, text="上联口 MAC 过滤阈值").pack(side=tk.LEFT)
        self.threshold_var = tk.StringVar(value="8")
        ttk.Entry(search_row, textvariable=self.threshold_var, width=5).pack(side=tk.LEFT, padx=(4, 12))

        self.hide_uplinks_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            search_row, text="隐藏上联 / Trunk 口", variable=self.hide_uplinks_var, command=self._render_rows,
        ).pack(side=tk.LEFT, padx=(0, 10))

        self.scan_btn = ttk.Button(search_row, text="开始定位", command=self._run_locate, style="Primary.TButton")
        self.scan_btn.pack(side=tk.RIGHT)

        self.summary_var = tk.StringVar(
            value="输入终端 IPv4（如 192.168.10.55）或 MAC（支持冒号/短横/点分格式），并发扫描已纳管交换机的 ARP 与 MAC 表。"
        )
        ttk.Label(
            body, textvariable=self.summary_var, foreground="#1E3A5F", font=("Microsoft YaHei UI", 9, "bold"),
            wraplength=820, justify=tk.LEFT,
        ).grid(row=1, column=0, sticky="w", pady=(0, 8))

        table_box = ttk.Frame(body)
        table_box.grid(row=2, column=0, sticky="nsew")
        table_box.columnconfigure(0, weight=1)
        table_box.rowconfigure(0, weight=1)

        cols = ("kind", "switch", "addr", "port", "vlan", "speed", "mac_cnt", "location")
        self.tree = ttk.Treeview(table_box, columns=cols, show="headings")
        for key, title, width in (
            ("kind", "端口判定", 165),
            ("switch", "交换机名称", 130),
            ("addr", "管理 IP", 110),
            ("port", "物理接口", 140),
            ("vlan", "VLAN", 60),
            ("speed", "速率", 60),
            ("mac_cnt", "MAC数", 58),
            ("location", "机房/机柜", 110),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor=tk.CENTER if key in {"vlan", "speed", "mac_cnt"} else tk.W)
        sb = ttk.Scrollbar(table_box, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.tag_configure("access", foreground="#16854B")
        self.tree.tag_configure("uplink", foreground="#68778C")
        self.tree.bind("<Double-1>", self._on_double_click)

        footer = ttk.Frame(body)
        footer.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(footer, text="提示：双击命中行可直接打开对应交换机的「设备详情中心」。", foreground="#68778C").pack(side=tk.LEFT)
        ttk.Button(footer, text="关闭", command=self.destroy, style="Secondary.TButton").pack(side=tk.RIGHT)

    def _run_locate(self) -> None:
        if self._scanning:
            return
        query = self.query_var.get().strip()
        if not query:
            messagebox.showwarning("提示", "请输入终端 IP 或 MAC 地址。", parent=self)
            return
        try:
            threshold = max(2, int(self.threshold_var.get()))
        except ValueError:
            messagebox.showerror("输入错误", "上联口 MAC 过滤阈值必须是大于等于 2 的整数。", parent=self)
            return
        self._scanning = True
        self.scan_btn.configure(state=tk.DISABLED, text="定位中...")
        self.tree.delete(*self.tree.get_children())
        self.summary_var.set("正在并发查询已纳管三层设备 ARP 表与交换机 MAC 转发表，请稍候...")

        def worker() -> None:
            result = locate_endpoint(query, self._targets, trunk_mac_threshold=threshold)
            try:
                self.after(0, lambda: self._on_done(result))
            except tk.TclError:
                pass

        threading.Thread(target=worker, name="endpoint-locator", daemon=True).start()

    def _on_done(self, result: dict[str, Any]) -> None:
        self._scanning = False
        try:
            self.scan_btn.configure(state=tk.NORMAL, text="开始定位")
        except tk.TclError:
            return
        if not result.get("ok"):
            self.summary_var.set(f"定位失败：{result.get('error', '未知错误')}")
            return
        self._last_result = result
        if result.get("note"):
            self.summary_var.set(result["note"])
            return
        ip_txt = result.get("ip") or "未知"
        mac_txt = result.get("mac") or "-"
        arp_src = "、".join(result.get("arp_sources", [])) or "直接按 MAC 查询"
        acc_cnt = len(result.get("access_matches", []))
        up_cnt = len(result.get("uplink_matches", []))
        self.summary_var.set(
            f"IP: {ip_txt}  ↔  MAC: {mac_txt}（ARP 来源：{arp_src}）｜"
            f"扫描 {result.get('scanned_switches', 0)} 台交换机：精准命中 {acc_cnt} 个接入口，过滤 {up_cnt} 个上联/Trunk 口"
        )
        self._render_rows()

    def _render_rows(self) -> None:
        self.tree.delete(*self.tree.get_children())
        if not self._last_result:
            return
        rows = list(self._last_result.get("access_matches", []))
        if not self.hide_uplinks_var.get():
            rows.extend(self._last_result.get("uplink_matches", []))
        for row in rows:
            tag = "uplink" if row.get("is_uplink") else "access"
            self.tree.insert(
                "",
                tk.END,
                values=(
                    row["classification"],
                    row["switch_name"],
                    row["switch_address"],
                    row["port_name"],
                    row["vlan"],
                    row["speed"],
                    row["port_mac_count"],
                    row.get("location") or "-",
                ),
                tags=(tag,),
            )

    def _on_double_click(self, _event: object = None) -> None:
        if not self._on_open_switch:
            return
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        if vals and len(vals) >= 2:
            self._on_open_switch(str(vals[1]))
