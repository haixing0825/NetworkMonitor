"""Switch configuration backup, encrypted read-only SSH credentials, and visual Diff viewer."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from app.core.config_backup import (
    VENDOR_BACKUP_COMMANDS,
    backup_targets_batch,
    diff_config_snapshots,
    forget_host_key,
    list_device_snapshots,
    read_snapshot_text,
)
from app.core.ssh_credentials import load_ssh_credentials, save_ssh_credentials
from app.gui.background import run_in_background

_VENDOR_CHOICES = ("auto", *tuple(VENDOR_BACKUP_COMMANDS.keys()))
_VENDOR_LABELS = {"auto": "自动识别 (默认华为/通用)", **{k: v["label"] for k, v in VENDOR_BACKUP_COMMANDS.items()}}


class SwitchConfigBackupDialog(tk.Toplevel):
    """3-tab workbench for read-only switch config backups, Diff archiving, and SSH templates."""

    def __init__(
        self,
        parent: tk.Misc,
        targets: list[dict[str, Any]],
        *,
        credentials_path: Path,
        backup_root: Path,
        on_update_targets: Callable[[list[dict[str, Any]]], None],
    ) -> None:
        super().__init__(parent)
        self._targets = [t.copy() for t in targets]
        self._cred_path = credentials_path
        self._backup_root = backup_root
        self._on_update_targets = on_update_targets
        self._credentials: list[dict[str, Any]] = load_ssh_credentials(credentials_path)
        self._backing_up = False
        self._selected_cred_idx: int | None = None

        self.title("交换机配置备份与 Diff 归档（严格只读）")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(880, 580)
        self.geometry("960x640")
        self._build_widgets()
        self._refresh_all()

    def _build_widgets(self) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        self.notebook = ttk.Notebook(body)
        self.notebook.grid(row=0, column=0, sticky="nsew")

        self._build_devices_tab()
        self._build_diff_tab()
        self._build_creds_tab()

        footer = ttk.Frame(body)
        footer.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(
            footer,
            text=f"归档目录：{self._backup_root}（仅在配置有实质变更时生成新快照；所有命令严格只读）",
            foreground="#68778C",
        ).pack(side=tk.LEFT)
        ttk.Button(footer, text="关闭", command=self.destroy, style="Secondary.TButton").pack(side=tk.RIGHT)

    # --- Tab 1: Devices & Backup execution ---
    def _build_devices_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        self.notebook.add(tab, text="设备备份与凭据绑定")

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.backup_status_var = tk.StringVar(value="先在「只读 SSH 凭据模板」中创建模板，再为目标交换机绑定并执行备份。")
        ttk.Label(bar, textvariable=self.backup_status_var, font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)

        btns = ttk.Frame(tab)
        btns.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(btns, text="绑定凭据模板").pack(side=tk.LEFT)
        self.bind_cred_var = tk.StringVar(value="")
        self.bind_cred_combo = ttk.Combobox(btns, textvariable=self.bind_cred_var, state="readonly", width=18)
        self.bind_cred_combo.pack(side=tk.LEFT, padx=(6, 8))
        ttk.Label(btns, text="厂商命令").pack(side=tk.LEFT)
        self.bind_vendor_var = tk.StringVar(value=_VENDOR_LABELS["auto"])
        ttk.Combobox(
            btns, textvariable=self.bind_vendor_var, values=tuple(_VENDOR_LABELS.values()), state="readonly", width=18,
        ).pack(side=tk.LEFT, padx=(6, 8))
        ttk.Button(btns, text="绑定选中设备", command=self._bind_selected, style="Secondary.TButton").pack(side=tk.LEFT)
        ttk.Button(
            btns, text="重置主机密钥信任", command=self._forget_selected_host_keys, style="Secondary.TButton",
        ).pack(side=tk.LEFT, padx=(8, 0))

        self.backup_all_btn = ttk.Button(btns, text="备份全部已绑定", command=lambda: self._run_backup(only_selected=False), style="Primary.TButton")
        self.backup_all_btn.pack(side=tk.RIGHT)
        self.backup_sel_btn = ttk.Button(btns, text="备份选中设备", command=lambda: self._run_backup(only_selected=True), style="Secondary.TButton")
        self.backup_sel_btn.pack(side=tk.RIGHT, padx=(0, 8))

        cols = ("name", "address", "cred", "vendor", "count", "latest", "changed")
        self.dev_tree = ttk.Treeview(tab, columns=cols, show="headings")
        for key, title, width in (
            ("name", "设备名称", 150),
            ("address", "管理 IP", 125),
            ("cred", "绑定 SSH 凭据", 145),
            ("vendor", "命令模板", 125),
            ("count", "归档版本", 76),
            ("latest", "最近变更时间", 148),
            ("changed", "上次变更行数", 92),
        ):
            self.dev_tree.heading(key, text=title)
            self.dev_tree.column(key, width=width, anchor=tk.CENTER if key in {"count", "changed"} else tk.W)
        sb = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.dev_tree.yview)
        self.dev_tree.configure(yscrollcommand=sb.set)
        self.dev_tree.grid(row=1, column=0, sticky="nsew")
        sb.grid(row=1, column=1, sticky="ns")
        self.dev_tree.bind("<Double-1>", self._jump_to_diff)

    # --- Tab 2: Version History & Diff Viewer ---
    def _build_diff_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        self.notebook.add(tab, text="版本历史与 Diff 对比")

        ctrl = ttk.Frame(tab)
        ctrl.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(ctrl, text="设备").pack(side=tk.LEFT)
        self.diff_dev_var = tk.StringVar()
        self.diff_dev_combo = ttk.Combobox(ctrl, textvariable=self.diff_dev_var, state="readonly", width=18)
        self.diff_dev_combo.pack(side=tk.LEFT, padx=(4, 10))
        self.diff_dev_combo.bind("<<ComboboxSelected>>", lambda _e: self._load_diff_versions())

        ttk.Label(ctrl, text="基准旧版本").pack(side=tk.LEFT)
        self.diff_old_var = tk.StringVar()
        self.diff_old_combo = ttk.Combobox(ctrl, textvariable=self.diff_old_var, state="readonly", width=18)
        self.diff_old_combo.pack(side=tk.LEFT, padx=(4, 10))
        self.diff_old_combo.bind("<<ComboboxSelected>>", lambda _e: self._render_diff())

        ttk.Label(ctrl, text="对比新版本").pack(side=tk.LEFT)
        self.diff_new_var = tk.StringVar()
        self.diff_new_combo = ttk.Combobox(ctrl, textvariable=self.diff_new_var, state="readonly", width=18)
        self.diff_new_combo.pack(side=tk.LEFT, padx=(4, 10))
        self.diff_new_combo.bind("<<ComboboxSelected>>", lambda _e: self._render_diff())

        ttk.Button(ctrl, text="导出新版本配置", command=self._export_selected_snapshot, style="Secondary.TButton").pack(side=tk.RIGHT)

        self.diff_text = tk.Text(tab, wrap=tk.NONE, font=("Consolas", 9), background="#0B1220", foreground="#E2E8F0", state=tk.DISABLED)
        self.diff_text.grid(row=1, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.diff_text.yview)
        hsb = ttk.Scrollbar(tab, orient=tk.HORIZONTAL, command=self.diff_text.xview)
        self.diff_text.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        self.diff_text.tag_configure("add", foreground="#34D399", background="#0B2E22")
        self.diff_text.tag_configure("del", foreground="#FDA4AF", background="#351520")
        self.diff_text.tag_configure("hunk", foreground="#38BDF8")
        self.diff_text.tag_configure("header", foreground="#F59E0B")
        self.diff_text.tag_configure("ctx", foreground="#CBD5E1")

    # --- Tab 3: Encrypted Reusable SSH Credentials ---
    def _build_creds_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)
        self.notebook.add(tab, text="只读 SSH 凭据模板")

        left = ttk.LabelFrame(tab, text="已保存模板（密码本机加密存储）", padding=8)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.cred_list = tk.Listbox(left, width=26, exportselection=False)
        self.cred_list.grid(row=0, column=0, sticky="nsew")
        self.cred_list.bind("<<ListboxSelect>>", self._on_cred_select)
        l_btns = ttk.Frame(left)
        l_btns.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(l_btns, text="新建", command=self._new_cred, style="Primary.TButton", width=7).pack(side=tk.LEFT)
        ttk.Button(l_btns, text="删除", command=self._delete_cred, style="Secondary.TButton", width=7).pack(side=tk.LEFT, padx=(6, 0))

        form = ttk.LabelFrame(tab, text="凭据详情（强烈建议使用设备只读监控账号）", padding=12)
        form.grid(row=0, column=1, sticky="nsew")
        form.columnconfigure(1, weight=1)

        self.cred_name_var = tk.StringVar()
        self.cred_user_var = tk.StringVar()
        self.cred_pass_var = tk.StringVar()
        self.cred_port_var = tk.StringVar(value="22")
        self.cred_vendor_var = tk.StringVar(value=_VENDOR_LABELS["auto"])

        for row, (label, var, show) in enumerate((
            ("模板名称 *", self.cred_name_var, ""),
            ("SSH 用户名 *", self.cred_user_var, ""),
            ("SSH 密码(留空保留原密码)", self.cred_pass_var, "*"),
            ("SSH 端口", self.cred_port_var, ""),
        )):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 10), pady=6)
            ttk.Entry(form, textvariable=var, show=show).grid(row=row, column=1, sticky="ew", pady=6)

        ttk.Label(form, text="默认厂商命令模板").grid(row=4, column=0, sticky=tk.W, padx=(0, 10), pady=6)
        ttk.Combobox(
            form, textvariable=self.cred_vendor_var, values=tuple(_VENDOR_LABELS.values()), state="readonly",
        ).grid(row=4, column=1, sticky="ew", pady=6)

        ttk.Label(
            form,
            text="安全说明：凭据使用本机派生密钥加密保存于 config/ssh_credentials.json，绝不写入日志，且脱敏配置包导出时自动剔除。",
            foreground="#68778C",
            wraplength=460,
            justify=tk.LEFT,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 12))
        ttk.Button(form, text="保存凭据模板", command=self._save_cred, style="Primary.TButton").grid(
            row=6, column=1, sticky="e",
        )

    def _vendor_key_from_label(self, label: str) -> str:
        for k, v in _VENDOR_LABELS.items():
            if v == label:
                return k
        return "auto"

    def _refresh_all(self) -> None:
        self._cred_by_id = {c["id"]: c for c in self._credentials}
        cred_options = ["(解除绑定)", *[f"{c['name']} ({c['username']}@:{c['port']})" for c in self._credentials]]
        self.bind_cred_combo.configure(values=cred_options)
        if cred_options:
            self.bind_cred_var.set(cred_options[1] if len(cred_options) > 1 else cred_options[0])

        self.dev_tree.delete(*self.dev_tree.get_children())
        dev_names: list[str] = []
        for idx, target in enumerate(self._targets):
            name = str(target.get("name") or "")
            if not name:
                continue
            dev_names.append(name)
            cid = str(target.get("ssh_credential_id") or "")
            cred = self._cred_by_id.get(cid)
            cred_lbl = cred["name"] if cred else "未绑定"
            v_key = str(target.get("ssh_vendor") or (cred.get("vendor") if cred else "auto") or "auto")
            snaps = list_device_snapshots(self._backup_root, name)
            latest_ts = snaps[0]["timestamp"].replace("T", " ") if snaps else "-"
            chg = str(snaps[0].get("changed_lines", 0)) if snaps else "-"
            self.dev_tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(name, target.get("address", ""), cred_lbl, _VENDOR_LABELS.get(v_key, v_key), len(snaps), latest_ts, chg),
            )

        self.diff_dev_combo.configure(values=dev_names)
        if dev_names and self.diff_dev_var.get() not in dev_names:
            self.diff_dev_var.set(dev_names[0])
        self._load_diff_versions()

        self.cred_list.delete(0, tk.END)
        for c in self._credentials:
            self.cred_list.insert(tk.END, f"{c['name']} ({c['username']})")

    def _bind_selected(self) -> None:
        sel = self.dev_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在设备列表中选择一个或多个目标设备。", parent=self)
            return
        picked_label = self.bind_cred_var.get()
        cred_id = ""
        if picked_label != "(解除绑定)":
            for c in self._credentials:
                if f"{c['name']} ({c['username']}@:{c['port']})" == picked_label:
                    cred_id = c["id"]
                    break
        vendor_key = self._vendor_key_from_label(self.bind_vendor_var.get())
        for iid in sel:
            idx = int(iid)
            if 0 <= idx < len(self._targets):
                self._targets[idx]["ssh_credential_id"] = cred_id
                self._targets[idx]["ssh_vendor"] = vendor_key
        self._on_update_targets([t.copy() for t in self._targets])
        self._refresh_all()
        self.backup_status_var.set(f"已更新 {len(sel)} 台设备的 SSH 凭据绑定。")

    def _run_backup(self, *, only_selected: bool) -> None:
        if self._backing_up:
            return
        if only_selected:
            sel = self.dev_tree.selection()
            if not sel:
                messagebox.showinfo("提示", "请先选择要备份的设备。", parent=self)
                return
            subset = [self._targets[int(i)] for i in sel if 0 <= int(i) < len(self._targets)]
        else:
            subset = list(self._targets)
        eligible = [t for t in subset if str(t.get("ssh_credential_id") or "") in self._cred_by_id]
        if not eligible:
            messagebox.showwarning("提示", "所选设备尚未绑定有效的只读 SSH 凭据模板。", parent=self)
            return
        self._backing_up = True
        self.backup_all_btn.configure(state=tk.DISABLED)
        self.backup_sel_btn.configure(state=tk.DISABLED)
        self.backup_status_var.set(f"正在并发拉取 {len(eligible)} 台设备的运行配置，请稍候...")

        run_in_background(
            self,
            lambda: backup_targets_batch(eligible, self._cred_by_id, self._cred_path.parent, self._backup_root),
            self._on_backup_done,
            on_error=lambda error: self._on_backup_done([{
                "name": "全部设备", "address": "-", "ok": False, "changed": False,
                "error": f"备份任务异常：{error}",
            }]),
            name="switch-config-backup",
        )

    def _on_backup_done(self, results: list[dict[str, Any]]) -> None:
        self._backing_up = False
        try:
            self.backup_all_btn.configure(state=tk.NORMAL)
            self.backup_sel_btn.configure(state=tk.NORMAL)
        except tk.TclError:
            return
        ok_list = [r for r in results if r.get("ok")]
        changed = [r for r in ok_list if r.get("changed")]
        failed = [r for r in results if not r.get("ok")]
        self.backup_status_var.set(
            f"备份完成：成功 {len(ok_list)} 台（配置有变更 {len(changed)} 台），失败 {len(failed)} 台。"
        )
        learned = [r for r in results if r.get("new_host_key")]
        if learned:
            self.backup_status_var.set(
                self.backup_status_var.get() + f" 首次连接 {len(learned)} 台，已记录主机密钥指纹（详见日志）。"
            )
        self._refresh_all()
        if failed:
            # Key changes first so the 6-line cap never hides the device the
            # "host key verification failed" title is about.
            failed.sort(key=lambda r: not r.get("host_key_changed"))
            err_lines = "\n".join(f"· {r['name']} ({r['address']}): {r.get('error', '失败')}" for r in failed[:6])
            if len(failed) > 6:
                err_lines += f"\n…… 另有 {len(failed) - 6} 台失败，详见日志"
            if any(r.get("host_key_changed") for r in failed):
                messagebox.showerror("SSH 主机密钥校验失败", err_lines, parent=self)
            else:
                messagebox.showwarning("部分设备备份失败", err_lines, parent=self)

    def _forget_selected_host_keys(self) -> None:
        sel = self.dev_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在设备列表中选择要重置主机密钥信任的设备。", parent=self)
            return
        picked = [self._targets[int(i)] for i in sel if 0 <= int(i) < len(self._targets)]
        names = "、".join(str(t.get("name") or t.get("address") or "") for t in picked[:5])
        if not messagebox.askyesno(
            "重置主机密钥信任",
            f"将清除以下设备已记录的 SSH 主机密钥：{names}\n\n"
            "仅在确认设备已更换或重新生成了 SSH 密钥时执行。"
            "下次备份会重新记录其新密钥，请届时在日志中核对指纹。是否继续？",
            parent=self,
        ):
            return
        removed = 0
        errors: list[str] = []
        for target in picked:
            cred = self._cred_by_id.get(str(target.get("ssh_credential_id") or ""))
            port = int(cred["port"]) if cred else 22
            label = str(target.get("name") or target.get("address") or "")
            try:
                if forget_host_key(self._cred_path.parent, str(target.get("address") or ""), port):
                    removed += 1
            except Exception as error:  # keep going: report every device's outcome
                errors.append(f"· {label}：{error}")
        status = f"已重置 {removed} 台设备的主机密钥信任，下次备份将重新记录。"
        if errors:
            status += f" {len(errors)} 台重置失败。"
            messagebox.showerror("部分设备重置失败", "\n".join(errors[:6]), parent=self)
        self.backup_status_var.set(status)

    def _jump_to_diff(self, _event: object = None) -> None:
        sel = self.dev_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._targets):
            self.diff_dev_var.set(str(self._targets[idx].get("name", "")))
            self._load_diff_versions()
            self.notebook.select(1)

    def _load_diff_versions(self) -> None:
        dev = self.diff_dev_var.get()
        snaps = list_device_snapshots(self._backup_root, dev) if dev else []
        files = [s["filename"] for s in snaps]
        self.diff_new_combo.configure(values=files)
        self.diff_old_combo.configure(values=files)
        if files:
            self.diff_new_var.set(files[0])
            self.diff_old_var.set(files[1] if len(files) > 1 else files[0])
        else:
            self.diff_new_var.set("")
            self.diff_old_var.set("")
        self._render_diff()

    def _render_diff(self) -> None:
        dev = self.diff_dev_var.get()
        old_f = self.diff_old_var.get()
        new_f = self.diff_new_var.get()
        self.diff_text.configure(state=tk.NORMAL)
        self.diff_text.delete("1.0", tk.END)
        if not dev or not new_f:
            self.diff_text.insert(tk.END, "该设备暂无已归档的配置快照。\n", "ctx")
            self.diff_text.configure(state=tk.DISABLED)
            return
        new_txt = read_snapshot_text(self._backup_root, dev, new_f)
        if not old_f or old_f == new_f:
            self.diff_text.insert(tk.END, f"=== 当前展示完整配置快照：{new_f} ===\n\n", "header")
            self.diff_text.insert(tk.END, new_txt, "ctx")
            self.diff_text.configure(state=tk.DISABLED)
            return
        old_txt = read_snapshot_text(self._backup_root, dev, old_f)
        diff_lines = diff_config_snapshots(old_txt, new_txt, old_label=old_f, new_label=new_f)
        if not diff_lines:
            self.diff_text.insert(tk.END, "两个版本配置内容完全一致，无差异。\n", "ctx")
        else:
            for item in diff_lines:
                self.diff_text.insert(tk.END, item["text"] + "\n", item["tag"])
        self.diff_text.configure(state=tk.DISABLED)

    def _export_selected_snapshot(self) -> None:
        dev = self.diff_dev_var.get()
        new_f = self.diff_new_var.get()
        if not dev or not new_f:
            messagebox.showinfo("提示", "暂无可导出的配置快照。", parent=self)
            return
        dest = filedialog.asksaveasfilename(
            parent=self, title="导出交换机配置", defaultextension=".cfg",
            filetypes=[("配置文件", "*.cfg"), ("文本文件", "*.txt")],
            initialfile=f"{dev}_{new_f}",
        )
        if not dest:
            return
        Path(dest).write_text(read_snapshot_text(self._backup_root, dev, new_f), encoding="utf-8")
        messagebox.showinfo("已导出", f"配置已导出至：\n{dest}", parent=self)

    def _on_cred_select(self, _event: object = None) -> None:
        sel = self.cred_list.curselection()
        if not sel:
            return
        idx = int(sel[0])
        self._selected_cred_idx = idx
        cred = self._credentials[idx]
        self.cred_name_var.set(cred["name"])
        self.cred_user_var.set(cred["username"])
        self.cred_pass_var.set("")
        self.cred_port_var.set(str(cred.get("port", 22)))
        self.cred_vendor_var.set(_VENDOR_LABELS.get(cred.get("vendor", "auto"), _VENDOR_LABELS["auto"]))

    def _new_cred(self) -> None:
        self._selected_cred_idx = None
        self.cred_list.selection_clear(0, tk.END)
        self.cred_name_var.set("核心交换机只读账号")
        self.cred_user_var.set("")
        self.cred_pass_var.set("")
        self.cred_port_var.set("22")
        self.cred_vendor_var.set(_VENDOR_LABELS["auto"])

    def _save_cred(self) -> None:
        draft: dict[str, Any] = {
            "name": self.cred_name_var.get().strip(),
            "username": self.cred_user_var.get().strip(),
            "password": self.cred_pass_var.get(),
            "port": self.cred_port_var.get().strip() or "22",
            "vendor": self._vendor_key_from_label(self.cred_vendor_var.get()),
        }
        updated = [c.copy() for c in self._credentials]
        if self._selected_cred_idx is not None and 0 <= self._selected_cred_idx < len(updated):
            draft["id"] = updated[self._selected_cred_idx]["id"]
            draft["password_enc"] = updated[self._selected_cred_idx].get("password_enc", "")
            updated[self._selected_cred_idx] = draft
        else:
            if not draft["password"]:
                messagebox.showerror("输入错误", "新建 SSH 凭据模板时必须填写密码。", parent=self)
                return
            updated.append(draft)
            self._selected_cred_idx = len(updated) - 1
        try:
            self._credentials = save_ssh_credentials(self._cred_path, updated)
        except (ValueError, OSError) as error:
            messagebox.showerror("保存失败", str(error), parent=self)
            return
        self.cred_pass_var.set("")
        self._refresh_all()
        messagebox.showinfo("已保存", "只读 SSH 凭据模板已加密保存。", parent=self)

    def _delete_cred(self) -> None:
        if self._selected_cred_idx is None or not (0 <= self._selected_cred_idx < len(self._credentials)):
            return
        name = self._credentials[self._selected_cred_idx]["name"]
        if not messagebox.askyesno("确认删除", f"确定删除 SSH 凭据模板「{name}」吗？", parent=self):
            return
        self._credentials.pop(self._selected_cred_idx)
        self._selected_cred_idx = None
        self._credentials = save_ssh_credentials(self._cred_path, self._credentials)
        self._refresh_all()
