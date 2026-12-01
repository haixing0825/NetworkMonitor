"""Interactive pure-Tkinter Canvas network topology map and LLDP neighbor discovery dialog."""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable

from app.core.snmp_check import discover_lldp_links
from app.core.topology import NODE_HEIGHT, NODE_WIDTH, build_topology_graph, compute_auto_layout
from app.gui.theme import PALETTE
from app.gui.background import run_in_background

_STATE_STYLE = {
    "up": {"fill": "#0D2B24", "outline": "#10B981", "badge": "#10B981", "label": "在线"},
    "slow": {"fill": "#2B2110", "outline": "#F59E0B", "badge": "#F59E0B", "label": "慢响应"},
    "down": {"fill": "#2A121D", "outline": "#F43F5E", "badge": "#F43F5E", "label": "离线"},
    "impacted": {"fill": "#22183A", "outline": "#A78BFA", "badge": "#A78BFA", "label": "受上游影响"},
    "unknown": {"fill": "#162033", "outline": "#64748B", "badge": "#64748B", "label": "未知"},
    "disabled": {"fill": "#111827", "outline": "#475569", "badge": "#475569", "label": "已停用"},
}

_EDGE_COLORS = {
    "up": "#10B981",
    "down": "#F43F5E",
    "impacted": "#A78BFA",
    "unknown": "#475569",
}

_ROLE_ICONS = {"switch": "SW", "server": "SV", "other": "ND"}


def _short(text: str, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[: max(1, limit - 1)] + "…"


class LldpDiscoveryDialog(tk.Toplevel):
    """Background SNMP LLDP neighbor scanner with user-confirmed uplink binding."""

    def __init__(
        self,
        parent: tk.Misc,
        targets: list[dict[str, Any]],
        *,
        on_apply: Callable[[list[dict[str, Any]]], None],
    ) -> None:
        super().__init__(parent)
        self._targets = [t.copy() for t in targets]
        self._on_apply = on_apply
        self._suggestions: list[dict[str, Any]] = []
        self._checked: dict[str, bool] = {}

        self.title("LLDP 拓扑邻居发现")
        self.resizable(True, True)
        self.transient(parent)
        self.minsize(720, 420)
        self.geometry("780x460")
        self._build_widgets()
        self._start_scan()

    def _build_widgets(self) -> None:
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        top = ttk.Frame(body)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.status_var = tk.StringVar(value="正在通过 SNMP 扫描已纳管设备的 LLDP 邻居表...")
        ttk.Label(top, textvariable=self.status_var, font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        self.rescan_btn = ttk.Button(top, text="重新扫描", command=self._start_scan, style="Secondary.TButton")
        self.rescan_btn.pack(side=tk.RIGHT)

        table_box = ttk.Frame(body)
        table_box.grid(row=1, column=0, sticky="nsew")
        table_box.columnconfigure(0, weight=1)
        table_box.rowconfigure(0, weight=1)

        cols = ("pick", "child", "local_port", "parent", "remote_port", "note")
        self.tree = ttk.Treeview(table_box, columns=cols, show="headings")
        for key, title, width in (
            ("pick", "选择", 52),
            ("child", "下联设备", 140),
            ("local_port", "本端端口", 120),
            ("parent", "建议上游设备", 140),
            ("remote_port", "对端端口", 120),
            ("note", "当前状态", 170),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor=tk.CENTER if key == "pick" else tk.W)
        sb = ttk.Scrollbar(table_box, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._toggle_selected)

        hint = ttk.Label(
            body,
            text="提示：点击行可勾选/取消；已有手工上游的设备默认不勾选，避免误覆盖手工配置。",
            foreground="#68778C",
        )
        hint.grid(row=2, column=0, sticky="w", pady=(8, 6))

        footer = ttk.Frame(body)
        footer.grid(row=3, column=0, sticky="ew")
        ttk.Button(footer, text="关闭", command=self.destroy, style="Secondary.TButton").pack(side=tk.RIGHT)
        self.apply_btn = ttk.Button(
            footer, text="应用勾选连线", command=self._apply, style="Primary.TButton", state=tk.DISABLED,
        )
        self.apply_btn.pack(side=tk.RIGHT, padx=(0, 8))

    def _start_scan(self) -> None:
        self.rescan_btn.configure(state=tk.DISABLED)
        self.apply_btn.configure(state=tk.DISABLED)
        self.tree.delete(*self.tree.get_children())
        self._suggestions = []
        self._checked = {}
        self.status_var.set("正在并发扫描 SNMP 设备的 LLDP 邻居信息，请稍候...")

        run_in_background(
            self,
            lambda: discover_lldp_links(self._targets),
            lambda outcome: self._on_scan_done(*outcome),
            on_error=self._on_scan_failed,
            name="lldp-discovery",
        )

    def _on_scan_failed(self, error: Exception) -> None:
        try:
            self.rescan_btn.configure(state=tk.NORMAL)
        except tk.TclError:
            return
        self.status_var.set(f"LLDP 扫描失败：{error}")

    def _on_scan_done(self, suggestions: list[dict[str, Any]], scanned: int) -> None:
        try:
            self.rescan_btn.configure(state=tk.NORMAL)
        except tk.TclError:
            return
        self._suggestions = suggestions
        if scanned == 0:
            self.status_var.set("当前没有启用的 SNMP 监控目标，无法扫描 LLDP。")
            return
        if not suggestions:
            self.status_var.set(f"已扫描 {scanned} 台 SNMP 设备，未发现可匹配到已纳管设备的 LLDP 邻居。")
            return
        self.status_var.set(f"已扫描 {scanned} 台 SNMP 设备，发现 {len(suggestions)} 条可匹配互联建议。")
        for idx, item in enumerate(suggestions):
            iid = str(idx)
            # Only pre-check links for devices without an existing manual parent and not already bound.
            checked = not item.get("has_existing_parent") and not item.get("already_bound")
            self._checked[iid] = checked
            if item.get("already_bound"):
                note = "已绑定（将补充上联口备注）"
            elif item.get("has_existing_parent"):
                note = f"已有上游：{item['existing_parent']}（需确认覆盖）"
            else:
                note = "新增上游连线"
            self.tree.insert(
                "",
                tk.END,
                iid=iid,
                values=(
                    "☑" if checked else "☐",
                    item["child"],
                    item["local_port"],
                    item["suggested_parent"],
                    item["remote_port"],
                    note,
                ),
            )
        self.apply_btn.configure(state=tk.NORMAL)

    def _on_click(self, event: tk.Event[tk.Misc]) -> None:
        row_id = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if row_id and col == "#1":
            self._toggle_row(row_id)

    def _toggle_selected(self, _event: tk.Event[tk.Misc]) -> None:
        sel = self.tree.selection()
        if sel:
            self._toggle_row(sel[0])

    def _toggle_row(self, row_id: str) -> None:
        if row_id not in self._checked:
            return
        self._checked[row_id] = not self._checked[row_id]
        vals = list(self.tree.item(row_id, "values"))
        vals[0] = "☑" if self._checked[row_id] else "☐"
        self.tree.item(row_id, values=vals)

    def _apply(self) -> None:
        picked = [
            self._suggestions[int(iid)]
            for iid, flag in self._checked.items()
            if flag and int(iid) < len(self._suggestions)
        ]
        if not picked:
            messagebox.showinfo("提示", "请先勾选至少一条建议连线。", parent=self)
            return
        self._on_apply(picked)
        self.destroy()


class TopologyPanel(ttk.Frame):
    """Pure Tkinter Canvas interactive network topology viewer and layout editor."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        on_open_target_detail: Callable[[str], None],
        on_save_layout: Callable[[dict[str, dict[str, float]]], None],
        on_open_lldp: Callable[[], None],
    ) -> None:
        super().__init__(parent, style="Workbench.TFrame", padding=(20, 16, 20, 12))
        self._on_open_target_detail = on_open_target_detail
        self._on_save_layout = on_save_layout
        self._on_open_lldp = on_open_lldp

        self._targets: list[dict[str, Any]] = []
        self._snapshot: dict[str, Any] | None = None
        self._slow_threshold_ms = 0
        self._positions: dict[str, dict[str, float]] = {}
        self._graph: dict[str, Any] = {"nodes": [], "edges": [], "counts": {}}

        self._scale = 1.0
        self._offset_x = 0.0
        self._offset_y = 0.0
        self._drag_node: str | None = None
        self._drag_start_world: tuple[float, float] = (0.0, 0.0)
        self._drag_node_origin: tuple[float, float] = (0.0, 0.0)
        self._drag_moved = False
        self._panning = False
        self._pan_start_screen: tuple[float, float] = (0.0, 0.0)
        self._pan_origin: tuple[float, float] = (0.0, 0.0)
        self._selected_node: str | None = None
        self._hovered_node: str | None = None
        self._node_hitboxes: list[tuple[float, float, float, float, str]] = []
        self._has_auto_fitted = False

        self._build_widgets()

    def _build_widgets(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        header = ttk.Frame(self, style="Workbench.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(0, weight=1)

        title_col = ttk.Frame(header, style="Workbench.TFrame")
        title_col.grid(row=0, column=0, sticky="w")
        ttk.Label(title_col, text="网络拓扑", style="PageTitle.TLabel").pack(anchor="w")
        self.summary_var = tk.StringVar(value="0 个节点 · 0 条连线")
        ttk.Label(title_col, textvariable=self.summary_var, style="TopbarSubtle.TLabel").pack(anchor="w", pady=(2, 0))

        actions = ttk.Frame(header, style="Workbench.TFrame")
        actions.grid(row=0, column=1, sticky="e")
        ttk.Button(actions, text="LLDP 邻居扫描", command=self._on_open_lldp, style="Primary.TButton").pack(side=tk.LEFT)
        ttk.Button(actions, text="一键自动排版", command=self.auto_layout, style="Secondary.TButton").pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(actions, text="适配画布", command=self.fit_to_view, style="Secondary.TButton").pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(actions, text="＋", width=3, command=lambda: self._zoom_by(1.18), style="Quiet.TButton").pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(actions, text="－", width=3, command=lambda: self._zoom_by(0.84), style="Quiet.TButton").pack(side=tk.LEFT, padx=(2, 0))

        canvas_card = tk.Frame(
            self, background="#0B1220", highlightbackground=PALETTE["border"], highlightthickness=1,
        )
        canvas_card.grid(row=1, column=0, sticky="nsew")
        canvas_card.columnconfigure(0, weight=1)
        canvas_card.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(canvas_card, background="#0B1220", highlightthickness=0, cursor="fleur")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", lambda _e: self._on_canvas_configure())
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-1>", self._on_double_click)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_by(1.12, e.x, e.y))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_by(0.89, e.x, e.y))

        footer = ttk.Frame(self, style="Workbench.TFrame")
        footer.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.info_var = tk.StringVar(value="拖拽节点可保存布局 · 拖拽空白处平移 · 滚轮缩放 · 双击节点打开设备详情")
        ttk.Label(footer, textvariable=self.info_var, style="TopbarSubtle.TLabel").pack(side=tk.LEFT)
        ttk.Label(
            footer,
            text="● 在线   ● 慢响应   ● 离线   ● 受上游影响   ● 未知",
            style="TopbarSubtle.TLabel",
        ).pack(side=tk.RIGHT)

    def refresh(
        self,
        targets: list[dict[str, Any]],
        snapshot: dict[str, Any] | None,
        *,
        saved_positions: dict[str, dict[str, float]] | None = None,
        slow_threshold_ms: int = 0,
    ) -> None:
        """Rebuild graph state from latest targets & monitoring snapshot and redraw."""
        self._targets = [t.copy() for t in targets]
        self._snapshot = snapshot
        self._slow_threshold_ms = int(slow_threshold_ms or 0)
        if saved_positions is not None:
            self._positions = {k: dict(v) for k, v in saved_positions.items()}

        self._graph = build_topology_graph(
            self._targets,
            self._snapshot,
            saved_positions=self._positions,
            slow_threshold_ms=self._slow_threshold_ms,
        )
        # Keep in-memory positions synchronized with newly added nodes.
        for node in self._graph["nodes"]:
            self._positions.setdefault(node["name"], {"x": node["x"], "y": node["y"]})

        counts = self._graph["counts"]
        self.summary_var.set(
            f"{counts.get('total', 0)} 个节点 · {counts.get('edges', 0)} 条连线"
            f" · 在线 {counts.get('up', 0)} · 离线 {counts.get('down', 0)}"
            + (f" · 受上游影响 {counts.get('impacted', 0)}" if counts.get("impacted") else "")
        )
        self._redraw()

    def auto_layout(self) -> None:
        """Reset all node positions to clean hierarchical auto-layout and persist."""
        if not self._targets:
            return
        self._positions = compute_auto_layout(self._targets)
        self._on_save_layout({k: dict(v) for k, v in self._positions.items()})
        self.refresh(
            self._targets,
            self._snapshot,
            saved_positions=self._positions,
            slow_threshold_ms=self._slow_threshold_ms,
        )
        self.fit_to_view()
        self.info_var.set("已按上游依赖关系重新自动排版并保存坐标")

    def fit_to_view(self) -> None:
        """Scale and center the canvas so every node fits comfortably inside the viewport."""
        nodes = self._graph.get("nodes", [])
        if not nodes or not self.canvas.winfo_exists():
            return
        cw = max(200, self.canvas.winfo_width())
        ch = max(200, self.canvas.winfo_height())
        min_x = min(n["x"] - NODE_WIDTH / 2 for n in nodes)
        max_x = max(n["x"] + NODE_WIDTH / 2 for n in nodes)
        min_y = min(n["y"] - NODE_HEIGHT / 2 for n in nodes)
        max_y = max(n["y"] + NODE_HEIGHT / 2 for n in nodes)
        span_x = max(120.0, max_x - min_x)
        span_y = max(100.0, max_y - min_y)
        margin = 48.0
        scale = min((cw - margin * 2) / span_x, (ch - margin * 2) / span_y, 1.15)
        self._scale = max(0.4, min(2.0, scale))
        world_cx = (min_x + max_x) / 2.0
        world_cy = (min_y + max_y) / 2.0
        self._offset_x = cw / 2.0 - world_cx * self._scale
        self._offset_y = ch / 2.0 - world_cy * self._scale
        self._has_auto_fitted = True
        self._redraw()

    def _on_canvas_configure(self) -> None:
        if not self._has_auto_fitted and self._graph.get("nodes"):
            self.fit_to_view()
        else:
            self._redraw()

    def _world_to_screen(self, x: float, y: float) -> tuple[float, float]:
        return x * self._scale + self._offset_x, y * self._scale + self._offset_y

    def _screen_to_world(self, sx: float, sy: float) -> tuple[float, float]:
        return (sx - self._offset_x) / self._scale, (sy - self._offset_y) / self._scale

    def _hit_test(self, sx: float, sy: float) -> str | None:
        for x1, y1, x2, y2, name in reversed(self._node_hitboxes):
            if x1 <= sx <= x2 and y1 <= sy <= y2:
                return name
        return None

    def _zoom_by(self, factor: float, pivot_x: float | None = None, pivot_y: float | None = None) -> None:
        new_scale = max(0.4, min(2.2, self._scale * factor))
        if abs(new_scale - self._scale) < 1e-4:
            return
        px = pivot_x if pivot_x is not None else self.canvas.winfo_width() / 2.0
        py = pivot_y if pivot_y is not None else self.canvas.winfo_height() / 2.0
        wx, wy = self._screen_to_world(px, py)
        self._scale = new_scale
        self._offset_x = px - wx * self._scale
        self._offset_y = py - wy * self._scale
        self._redraw()

    def _on_wheel(self, event: tk.Event[tk.Misc]) -> None:
        delta = getattr(event, "delta", 0)
        factor = 1.12 if delta > 0 else 0.89
        self._zoom_by(factor, float(event.x), float(event.y))

    def _on_press(self, event: tk.Event[tk.Misc]) -> None:
        hit = self._hit_test(float(event.x), float(event.y))
        self._drag_moved = False
        if hit:
            self._drag_node = hit
            self._selected_node = hit
            self._drag_start_world = self._screen_to_world(float(event.x), float(event.y))
            pos = self._positions.get(hit, {"x": 0.0, "y": 0.0})
            self._drag_node_origin = (pos["x"], pos["y"])
            self._panning = False
            self._update_info_bar(hit)
            self._redraw()
        else:
            self._drag_node = None
            self._panning = True
            self._pan_start_screen = (float(event.x), float(event.y))
            self._pan_origin = (self._offset_x, self._offset_y)

    def _on_drag(self, event: tk.Event[tk.Misc]) -> None:
        if self._drag_node:
            wx, wy = self._screen_to_world(float(event.x), float(event.y))
            dx = wx - self._drag_start_world[0]
            dy = wy - self._drag_start_world[1]
            if abs(dx) > 2 or abs(dy) > 2:
                self._drag_moved = True
            nx = round(self._drag_node_origin[0] + dx, 1)
            ny = round(self._drag_node_origin[1] + dy, 1)
            self._positions[self._drag_node] = {"x": nx, "y": ny}
            for node in self._graph["nodes"]:
                if node["name"] == self._drag_node:
                    node["x"], node["y"] = nx, ny
                    break
            self._redraw()
        elif self._panning:
            self._offset_x = self._pan_origin[0] + (float(event.x) - self._pan_start_screen[0])
            self._offset_y = self._pan_origin[1] + (float(event.y) - self._pan_start_screen[1])
            self._redraw()

    def _on_release(self, _event: tk.Event[tk.Misc]) -> None:
        if self._drag_node and self._drag_moved:
            self._on_save_layout({k: dict(v) for k, v in self._positions.items()})
            self.info_var.set(f"已保存节点「{self._drag_node}」的新位置")
        self._drag_node = None
        self._panning = False

    def _on_double_click(self, event: tk.Event[tk.Misc]) -> None:
        hit = self._hit_test(float(event.x), float(event.y))
        if hit:
            self._on_open_target_detail(hit)

    def _on_motion(self, event: tk.Event[tk.Misc]) -> None:
        hit = self._hit_test(float(event.x), float(event.y))
        if hit != self._hovered_node:
            self._hovered_node = hit
            self.canvas.configure(cursor="hand2" if hit else "fleur")
            if hit:
                self._update_info_bar(hit)

    def _update_info_bar(self, node_name: str) -> None:
        node = next((n for n in self._graph.get("nodes", []) if n["name"] == node_name), None)
        if not node:
            return
        style = _STATE_STYLE.get(node["state"], _STATE_STYLE["unknown"])
        lat = f" · {float(node['latency']):.1f} ms" if node.get("latency") is not None else ""
        parent = f" · 上游：{node['parent']}" if node.get("parent") else ""
        loc = f" · 位置：{node['location']}" if node.get("location") else ""
        tag = f" · 资产：{node['asset_tag']}" if node.get("asset_tag") else ""
        impact = f"（受上游 {node['down_ancestor']} 影响）" if node.get("down_ancestor") else ""
        self.info_var.set(
            f"{node['name']} ({node['address']}) · {style['label']}{impact}{lat}{parent}{loc}{tag}  [双击打开详情]"
        )

    def _redraw(self) -> None:
        if not self.canvas.winfo_exists():
            return
        canvas = self.canvas
        canvas.delete("all")
        self._node_hitboxes = []

        cw = max(1, canvas.winfo_width())
        ch = max(1, canvas.winfo_height())

        # Subtle dot grid background
        step = max(24, int(36 * self._scale))
        start_x = int(self._offset_x % step)
        start_y = int(self._offset_y % step)
        for gx in range(start_x, cw, step):
            for gy in range(start_y, ch, step):
                canvas.create_oval(gx, gy, gx + 1.5, gy + 1.5, fill="#1E293B", outline="")

        nodes = self._graph.get("nodes", [])
        edges = self._graph.get("edges", [])
        if not nodes:
            canvas.create_text(
                cw / 2,
                ch / 2,
                text="暂无监控目标，添加设备并配置「上游设备」或运行「LLDP 邻居扫描」即可生成网络拓扑。",
                fill="#94A3B8",
                font=("Microsoft YaHei UI", 11),
            )
            return

        node_by_name = {n["name"]: n for n in nodes}

        # Draw edges first
        for edge in edges:
            src = node_by_name.get(edge["source"])
            dst = node_by_name.get(edge["target"])
            if not src or not dst:
                continue
            x1, y1 = self._world_to_screen(src["x"], src["y"])
            x2, y2 = self._world_to_screen(dst["x"], dst["y"])
            color = _EDGE_COLORS.get(edge["state"], "#475569")
            dash = (5, 3) if edge["state"] in {"down", "impacted"} else ()
            width = max(1.5, 2.0 * self._scale)
            canvas.create_line(x1, y1, x2, y2, fill=color, width=width, dash=dash, smooth=True)
            if edge.get("label") and self._scale >= 0.7:
                mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                canvas.create_text(
                    mx,
                    my - 8,
                    text=edge["label"],
                    fill="#94A3B8",
                    font=("Segoe UI", max(7, int(8 * self._scale))),
                )

        # Draw nodes on top
        hw = (NODE_WIDTH / 2.0) * self._scale
        hh = (NODE_HEIGHT / 2.0) * self._scale
        r = max(4.0, 9.0 * self._scale)
        title_size = max(7, int(9.5 * self._scale))
        sub_size = max(6, int(8 * self._scale))

        for node in nodes:
            cx, cy = self._world_to_screen(node["x"], node["y"])
            x1, y1, x2, y2 = cx - hw, cy - hh, cx + hw, cy + hh
            style = _STATE_STYLE.get(node["state"], _STATE_STYLE["unknown"])
            is_selected = node["name"] == self._selected_node
            border_w = (2.5 if is_selected else 1.5) * max(0.8, self._scale)
            outline = "#38BDF8" if is_selected else style["outline"]

            # Rounded card polygon
            pts = [
                x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
                x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
                x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
            ]
            canvas.create_polygon(pts, smooth=True, fill=style["fill"], outline=outline, width=border_w)

            # Status dot + role pill
            dot_r = max(3.0, 4.5 * self._scale)
            dot_x = x1 + 12 * self._scale
            dot_y = y1 + 16 * self._scale
            canvas.create_oval(
                dot_x - dot_r, dot_y - dot_r, dot_x + dot_r, dot_y + dot_r,
                fill=style["badge"], outline="",
            )
            role_tag = _ROLE_ICONS.get(node["device_role"], "ND")
            canvas.create_text(
                x2 - 10 * self._scale,
                dot_y,
                anchor="e",
                text=role_tag,
                fill="#94A3B8",
                font=("Segoe UI", max(6, int(7.5 * self._scale)), "bold"),
            )
            canvas.create_text(
                x1 + 22 * self._scale,
                dot_y,
                anchor="w",
                text=_short(node["name"], 13),
                fill="#F1F5F9",
                font=("Microsoft YaHei UI", title_size, "bold"),
            )
            lat_str = f" {float(node['latency']):.0f}ms" if node.get("latency") is not None else ""
            sub_text = f"{_short(node['address'], 16)}{lat_str}"
            canvas.create_text(
                x1 + 12 * self._scale,
                y1 + 38 * self._scale,
                anchor="w",
                text=sub_text,
                fill="#94A3B8",
                font=("Segoe UI", sub_size),
            )
            if self._scale >= 0.72:
                status_line = f"受 {node['down_ancestor']} 影响" if node.get("down_ancestor") else style["label"]
                if node.get("location") and not node.get("down_ancestor"):
                    status_line = f"{status_line} · {_short(node['location'], 10)}"
                canvas.create_text(
                    x1 + 12 * self._scale,
                    y2 - 10 * self._scale,
                    anchor="w",
                    text=status_line,
                    fill=style["badge"],
                    font=("Microsoft YaHei UI", max(6, int(7.5 * self._scale))),
                )

            self._node_hitboxes.append((x1, y1, x2, y2, node["name"]))
