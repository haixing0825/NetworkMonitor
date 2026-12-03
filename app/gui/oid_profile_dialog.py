"""Visual editor and live SNMP probe tester for config/custom_oid_profiles.json."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from app.core.snmp_check import probe_oid_profile
from app.core.snmp_profiles import (
    VENDOR_PROFILES,
    get_custom_profiles,
    load_custom_profiles,
    normalize_oid_profile,
    save_custom_profiles,
)
from app.gui.background import run_in_background


def _join_csv(items: Any) -> str:
    if not items:
        return ""
    return ", ".join(str(x) for x in items)


class CustomOidProfileDialog(tk.Toplevel):
    """Manage custom SNMP OID vendor templates with inline live-device OID probing."""

    def __init__(
        self,
        parent: tk.Misc,
        profiles_path: Path,
        targets: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(parent)
        self._path = profiles_path
        self._targets = [t.copy() for t in (targets or []) if str(t.get("check_type", "")).lower() == "snmp"]
        self._profiles: list[dict[str, Any]] = load_custom_profiles(profiles_path) or get_custom_profiles()
        self._current_idx: int | None = None
        self._probing = False

        self.title("自定义 SNMP OID 模板管理")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(860, 580)
        self.geometry("920x620")
        self._build_widgets()
        self._refresh_list()

    def _build_widgets(self) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        # Left column: profile list + built-in reference button
        left = ttk.LabelFrame(body, text="自定义模板列表", padding=8)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)

        self.listbox = tk.Listbox(left, width=26, exportselection=False)
        self.listbox.grid(row=0, column=0, sticky="nsew")
        self.listbox.bind("<<ListboxSelect>>", self._on_select)

        l_btns = ttk.Frame(left)
        l_btns.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(l_btns, text="新建", command=self._new_profile, style="Primary.TButton", width=7).pack(side=tk.LEFT)
        ttk.Button(l_btns, text="删除", command=self._delete_profile, style="Secondary.TButton", width=7).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(
            left, text=f"查看内置厂商库 ({len(VENDOR_PROFILES)} 个)", command=self._show_builtin_ref, style="Quiet.TButton",
        ).grid(row=2, column=0, sticky="ew", pady=(6, 0))

        # Right column: form + live probe tester
        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)

        form = ttk.LabelFrame(right, text="模板参数（OID 多个请用逗号分隔，自定义模板优先于内置厂商库匹配）", padding=10)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)

        self.label_var = tk.StringVar()
        self.prefixes_var = tk.StringVar()
        self.keywords_var = tk.StringVar()
        self.cpu_var = tk.StringVar()
        self.mem_var = tk.StringVar()
        self.temp_var = tk.StringVar()
        self.fan_var = tk.StringVar()
        self.fan_ok_var = tk.StringVar(value="1")
        self.psu_var = tk.StringVar()
        self.psu_ok_var = tk.StringVar(value="1")
        self.ddm_rx_var = tk.StringVar()
        self.ddm_tx_var = tk.StringVar()
        self.ddm_scale_var = tk.StringVar(value="0.01")

        self._row(form, 0, "模板名称 *", self.label_var)
        self._row(form, 1, "企业 OID 前缀", self.prefixes_var)
        self._row(form, 2, "sysDescr 关键字", self.keywords_var)
        self._row(form, 3, "CPU OID", self.cpu_var)
        self._row(form, 4, "内存 OID", self.mem_var)
        self._row(form, 5, "温度 OID", self.temp_var)

        fan_row = ttk.Frame(form)
        fan_row.grid(row=6, column=1, sticky="ew", pady=3)
        ttk.Label(form, text="风扇状态 OID").grid(row=6, column=0, sticky=tk.W, padx=(0, 8), pady=3)
        ttk.Entry(fan_row, textvariable=self.fan_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(fan_row, text="正常值").pack(side=tk.LEFT, padx=(8, 4))
        ttk.Entry(fan_row, textvariable=self.fan_ok_var, width=8).pack(side=tk.LEFT)

        psu_row = ttk.Frame(form)
        psu_row.grid(row=7, column=1, sticky="ew", pady=3)
        ttk.Label(form, text="电源状态 OID").grid(row=7, column=0, sticky=tk.W, padx=(0, 8), pady=3)
        ttk.Entry(psu_row, textvariable=self.psu_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(psu_row, text="正常值").pack(side=tk.LEFT, padx=(8, 4))
        ttk.Entry(psu_row, textvariable=self.psu_ok_var, width=8).pack(side=tk.LEFT)

        ddm_row = ttk.Frame(form)
        ddm_row.grid(row=8, column=1, sticky="ew", pady=3)
        ttk.Label(form, text="光功率 Rx / Tx OID").grid(row=8, column=0, sticky=tk.W, padx=(0, 8), pady=3)
        ttk.Entry(ddm_row, textvariable=self.ddm_rx_var, width=22).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(ddm_row, text="/").pack(side=tk.LEFT, padx=4)
        ttk.Entry(ddm_row, textvariable=self.ddm_tx_var, width=22).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(ddm_row, text="倍率").pack(side=tk.LEFT, padx=(8, 4))
        ttk.Entry(ddm_row, textvariable=self.ddm_scale_var, width=6).pack(side=tk.LEFT)

        form_btns = ttk.Frame(form)
        form_btns.grid(row=9, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(form_btns, text="保存当前模板", command=self._save_current, style="Primary.TButton").pack(side=tk.RIGHT)

        # Live probe section
        probe_box = ttk.LabelFrame(right, text="在线探测测试（验证上方 OID 能否正常读数）", padding=10)
        probe_box.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        probe_box.columnconfigure(0, weight=1)
        probe_box.rowconfigure(1, weight=1)

        p_top = ttk.Frame(probe_box)
        p_top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.probe_ip_var = tk.StringVar(value=str(self._targets[0].get("address", "")) if self._targets else "")
        self.probe_comm_var = tk.StringVar(value=str(self._targets[0].get("snmp_community", "public")) if self._targets else "public")
        self.probe_port_var = tk.StringVar(value="161")

        ttk.Label(p_top, text="目标 IP").pack(side=tk.LEFT)
        ip_values = [str(t.get("address", "")) for t in self._targets if t.get("address")]
        ttk.Combobox(p_top, textvariable=self.probe_ip_var, values=ip_values, width=18).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(p_top, text="Community").pack(side=tk.LEFT)
        ttk.Entry(p_top, textvariable=self.probe_comm_var, show="*", width=12).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(p_top, text="端口").pack(side=tk.LEFT)
        ttk.Entry(p_top, textvariable=self.probe_port_var, width=5).pack(side=tk.LEFT, padx=(4, 8))
        self.probe_btn = ttk.Button(p_top, text="开始探测", command=self._run_probe, style="Secondary.TButton")
        self.probe_btn.pack(side=tk.RIGHT)

        self.probe_output = tk.Text(probe_box, height=7, wrap=tk.WORD, state=tk.DISABLED)
        self.probe_output.grid(row=1, column=0, sticky="nsew")

        footer = ttk.Frame(body)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Label(footer, text=f"配置文件：{self._path}", foreground="#68778C").pack(side=tk.LEFT)
        ttk.Button(footer, text="关闭", command=self.destroy, style="Secondary.TButton").pack(side=tk.RIGHT)

    @staticmethod
    def _row(parent: tk.Misc, row: int, label: str, var: tk.StringVar) -> ttk.Entry:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=3)
        entry = ttk.Entry(parent, textvariable=var)
        entry.grid(row=row, column=1, sticky="ew", pady=3)
        return entry

    def _refresh_list(self) -> None:
        self.listbox.delete(0, tk.END)
        for p in self._profiles:
            self.listbox.insert(tk.END, str(p.get("label") or p.get("id")))
        if self._profiles and self._current_idx is not None and 0 <= self._current_idx < len(self._profiles):
            self.listbox.selection_set(self._current_idx)
            self._load_form(self._profiles[self._current_idx])
        elif self._profiles:
            self._current_idx = 0
            self.listbox.selection_set(0)
            self._load_form(self._profiles[0])
        else:
            self._current_idx = None
            self._clear_form()

    def _clear_form(self) -> None:
        for var in (
            self.label_var, self.prefixes_var, self.keywords_var,
            self.cpu_var, self.mem_var, self.temp_var,
            self.fan_var, self.psu_var, self.ddm_rx_var, self.ddm_tx_var,
        ):
            var.set("")
        self.fan_ok_var.set("1")
        self.psu_ok_var.set("1")
        self.ddm_scale_var.set("0.01")

    def _load_form(self, profile: dict[str, Any]) -> None:
        self.label_var.set(str(profile.get("label", "")))
        self.prefixes_var.set(_join_csv(profile.get("enterprise_prefixes")))
        self.keywords_var.set(_join_csv(profile.get("keywords")))
        self.cpu_var.set(_join_csv(profile.get("cpu_oids")))
        self.mem_var.set(_join_csv(profile.get("mem_oids")))
        self.temp_var.set(_join_csv(profile.get("temp_oids")))
        self.fan_var.set(_join_csv(profile.get("fan_status_oids")))
        self.fan_ok_var.set(_join_csv(profile.get("fan_ok_values", (1,))))
        self.psu_var.set(_join_csv(profile.get("psu_status_oids")))
        self.psu_ok_var.set(_join_csv(profile.get("psu_ok_values", (1,))))
        self.ddm_rx_var.set(_join_csv(profile.get("ddm_rx_oids")))
        self.ddm_tx_var.set(_join_csv(profile.get("ddm_tx_oids")))
        self.ddm_scale_var.set(str(profile.get("ddm_scale", 0.01)))

    def _on_select(self, _event: object = None) -> None:
        sel = self.listbox.curselection()
        if sel:
            self._current_idx = int(sel[0])
            self._load_form(self._profiles[self._current_idx])

    def _new_profile(self) -> None:
        self._current_idx = None
        self.listbox.selection_clear(0, tk.END)
        self._clear_form()
        self.label_var.set("自定义国产设备模板")

    def _collect_draft(self) -> dict[str, Any]:
        existing_id = ""
        if self._current_idx is not None and 0 <= self._current_idx < len(self._profiles):
            existing_id = str(self._profiles[self._current_idx].get("id", ""))
        return normalize_oid_profile({
            "id": existing_id,
            "label": self.label_var.get(),
            "enterprise_prefixes": self.prefixes_var.get(),
            "keywords": self.keywords_var.get(),
            "cpu_oids": self.cpu_var.get(),
            "mem_oids": self.mem_var.get(),
            "temp_oids": self.temp_var.get(),
            "fan_status_oids": self.fan_var.get(),
            "fan_ok_values": self.fan_ok_var.get(),
            "psu_status_oids": self.psu_var.get(),
            "psu_ok_values": self.psu_ok_var.get(),
            "ddm_rx_oids": self.ddm_rx_var.get(),
            "ddm_tx_oids": self.ddm_tx_var.get(),
            "ddm_scale": self.ddm_scale_var.get(),
        })

    def _save_current(self) -> None:
        try:
            draft = self._collect_draft()
        except ValueError as error:
            messagebox.showerror("模板参数错误", str(error), parent=self)
            return
        if self._current_idx is not None and 0 <= self._current_idx < len(self._profiles):
            self._profiles[self._current_idx] = draft
        else:
            self._profiles.append(draft)
            self._current_idx = len(self._profiles) - 1
        try:
            self._profiles = save_custom_profiles(self._path, self._profiles)
        except OSError as error:
            messagebox.showerror("保存失败", str(error), parent=self)
            return
        self._refresh_list()
        messagebox.showinfo("已保存", f"自定义 OID 模板「{draft['label']}」已保存并立即生效。", parent=self)

    def _delete_profile(self) -> None:
        if self._current_idx is None or not (0 <= self._current_idx < len(self._profiles)):
            return
        name = self._profiles[self._current_idx]["label"]
        if not messagebox.askyesno("确认删除", f"确定删除自定义 OID 模板「{name}」吗？", parent=self):
            return
        self._profiles.pop(self._current_idx)
        self._current_idx = 0 if self._profiles else None
        self._profiles = save_custom_profiles(self._path, self._profiles)
        self._refresh_list()

    def _set_probe_output(self, text: str) -> None:
        self.probe_output.configure(state=tk.NORMAL)
        self.probe_output.delete("1.0", tk.END)
        self.probe_output.insert("1.0", text)
        self.probe_output.configure(state=tk.DISABLED)

    def _run_probe(self) -> None:
        if self._probing:
            return
        ip = self.probe_ip_var.get().strip()
        if not ip:
            messagebox.showwarning("提示", "请先填写要探测的设备 IP。", parent=self)
            return
        try:
            port = int(self.probe_port_var.get())
            draft = self._collect_draft()
        except ValueError as error:
            messagebox.showerror("参数错误", str(error), parent=self)
            return
        comm = self.probe_comm_var.get().strip() or "public"
        self._probing = True
        self.probe_btn.configure(state=tk.DISABLED, text="探测中...")
        self._set_probe_output(f"正在向 {ip}:{port} 发起 SNMP OID 探测，请稍候...")

        run_in_background(
            self,
            lambda: probe_oid_profile(ip, draft, port=port, community=comm),
            self._on_probe_done,
            on_error=lambda error: self._on_probe_done({"ok": False, "error": str(error)}),
            name="oid-profile-probe",
        )

    def _on_probe_done(self, res: dict[str, Any]) -> None:
        self._probing = False
        try:
            self.probe_btn.configure(state=tk.NORMAL, text="开始探测")
        except tk.TclError:
            return
        if not res.get("ok"):
            self._set_probe_output(f"探测失败：{res.get('error', '未知错误')}")
            return
        fan = res.get("fan")
        psu = res.get("psu")
        lines = [
            f"✓ 设备名：{res.get('sys_name') or '-'}",
            f"  sysObjectID：{res.get('sys_object_id') or '-'}",
            f"  sysDescr：{res.get('sys_descr') or '-'}",
            f"  CPU：{res['cpu']}%" if res.get("cpu") is not None else "  CPU：未读取到（可检查 CPU OID）",
            f"  内存：{res['mem']}%" if res.get("mem") is not None else "  内存：未读取到（可检查内存 OID）",
            f"  温度：{res['temp']}℃" if res.get("temp") is not None else "  温度：未读取到",
            f"  风扇：{fan['ok']}/{fan['total']} 正常" if fan else "  风扇：未读取到",
            f"  电源：{psu['ok']}/{psu['total']} 正常" if psu else "  电源：未读取到",
            f"  光模块 DDM：{res.get('ddm_count', 0)} 个通道（最低收光 {res['min_rx_dbm']} dBm）"
            if res.get("ddm_count")
            else "  光模块 DDM：未读取到",
        ]
        self._set_probe_output("\n".join(lines))

    def _show_builtin_ref(self) -> None:
        win = tk.Toplevel(self)
        win.title("内置国产/主流厂商 OID 模板参考")
        win.transient(self)
        win.geometry("760x440")
        tree = ttk.Treeview(win, columns=("label", "prefix", "metrics"), show="headings")
        for key, title, width in (("label", "厂商模板", 220), ("prefix", "企业 OID 前缀", 220), ("metrics", "已内置采集项", 290)):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor=tk.W)
        for p in VENDOR_PROFILES:
            caps = [
                name
                for flag, name in (
                    (p.get("cpu_oids"), "CPU"),
                    (p.get("mem_oids"), "内存"),
                    (p.get("temp_oids"), "温度"),
                    (p.get("fan_status_oids"), "风扇"),
                    (p.get("psu_status_oids"), "电源"),
                    (p.get("ddm_rx_oids"), "光模块DDM"),
                )
                if flag
            ]
            tree.insert("", tk.END, values=(p["label"], ", ".join(p["enterprise_prefixes"]), " / ".join(caps) or "-"))
        sb = ttk.Scrollbar(win, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(10, 0), pady=10)
        sb.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 10), pady=10)
