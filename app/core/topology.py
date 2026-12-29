"""Pure topology graph builder, hierarchical auto-layout, and LLDP suggestion applier."""
from __future__ import annotations

import re
from collections import defaultdict, deque
from typing import Any

from app.core.ops_reports import find_down_ancestor
from app.utils.redaction import redact_text, safe_address

_UPLINK_NOTE_RE = re.compile(r"上联口[:：]\s*([^\n；;]+)")

NODE_WIDTH = 158
NODE_HEIGHT = 64
H_GAP = 42
V_GAP = 86


def compute_auto_layout(targets: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Assign deterministic top-down layered coordinates from target parent relationships."""
    names = [str(t.get("name") or "").strip() for t in targets if str(t.get("name") or "").strip()]
    name_set = set(names)
    parent_of: dict[str, str] = {}
    children_of: dict[str, list[str]] = defaultdict(list)

    for target in targets:
        name = str(target.get("name") or "").strip()
        if not name:
            continue
        parent = str(target.get("parent") or "").strip()
        if parent and parent in name_set and parent != name:
            parent_of[name] = parent
            children_of[parent].append(name)

    # Identify roots (including cycle breakers if manual config formed a cycle).
    roots = [n for n in names if n not in parent_of]
    visited: set[str] = set()
    depth_of: dict[str, int] = {}
    ordered_by_depth: dict[int, list[str]] = defaultdict(list)

    def _bfs(start_nodes: list[str]) -> None:
        q: deque[tuple[str, int]] = deque()
        for root in start_nodes:
            if root not in visited:
                visited.add(root)
                q.append((root, 0))
        while q:
            cur, depth = q.popleft()
            depth_of[cur] = depth
            ordered_by_depth[depth].append(cur)
            for child in children_of.get(cur, []):
                if child not in visited:
                    visited.add(child)
                    q.append((child, depth + 1))

    _bfs(roots)
    # Break any pure cycle component deterministically.
    for name in names:
        if name not in visited:
            _bfs([name])

    positions: dict[str, dict[str, float]] = {}
    max_cols = max((len(row) for row in ordered_by_depth.values()), default=1)
    canvas_center_x = max(520.0, (max_cols * (NODE_WIDTH + H_GAP)) / 2.0 + 80.0)

    for depth in sorted(ordered_by_depth):
        row = ordered_by_depth[depth]
        row_width = len(row) * NODE_WIDTH + max(0, len(row) - 1) * H_GAP
        start_x = canvas_center_x - row_width / 2.0 + NODE_WIDTH / 2.0
        y = 74.0 + depth * (NODE_HEIGHT + V_GAP)
        for idx, name in enumerate(row):
            x = start_x + idx * (NODE_WIDTH + H_GAP)
            positions[name] = {"x": round(x, 1), "y": round(y, 1)}
    return positions


def _extract_uplink_label(notes: str) -> str:
    match = _UPLINK_NOTE_RE.search(str(notes or ""))
    if not match:
        return ""
    label = match.group(1).strip()
    return label if len(label) <= 28 else label[:27] + "…"


def build_topology_graph(
    targets: list[dict[str, Any]],
    snapshot: dict[str, Any] | None = None,
    *,
    saved_positions: dict[str, dict[str, float]] | None = None,
    slow_threshold_ms: int = 0,
) -> dict[str, Any]:
    """Build render-ready topology nodes and edges with live status & upstream impact."""
    auto_pos = compute_auto_layout(targets)
    saved = saved_positions or {}

    snap_by_name: dict[str, dict[str, Any]] = {}
    status_by_name: dict[str, str] = {}
    if isinstance(snapshot, dict):
        for row in snapshot.get("targets", []):
            rname = str(row.get("name") or "").strip()
            if rname:
                snap_by_name[rname] = row
                status_by_name[rname] = str(row.get("status") or "unknown")

    targets_by_name = {
        str(t.get("name") or "").strip(): t
        for t in targets
        if str(t.get("name") or "").strip()
    }
    slow_limit = max(0, int(slow_threshold_ms or 0))

    nodes: list[dict[str, Any]] = []
    node_state_map: dict[str, str] = {}
    for name, target in targets_by_name.items():
        snap = snap_by_name.get(name, {})
        raw_status = str(snap.get("status") or "unknown")
        latency = snap.get("latency")
        down_ancestor = None
        if not target.get("enabled", True):
            visual_state = "disabled"
        elif raw_status == "down":
            down_ancestor = find_down_ancestor(target, status_by_name, targets_by_name)
            visual_state = "impacted" if down_ancestor else "down"
        elif raw_status == "up":
            is_slow = False
            if slow_limit > 0 and latency is not None:
                try:
                    is_slow = float(latency) >= slow_limit
                except (TypeError, ValueError):
                    is_slow = False
            visual_state = "slow" if is_slow else "up"
        else:
            visual_state = "unknown"

        pos = saved.get(name) or auto_pos.get(name) or {"x": 200.0, "y": 100.0}
        node_state_map[name] = visual_state
        address = str(target.get("address") or "")
        nodes.append(
            {
                "name": name,
                "key": f"{name}|{address}|{target.get('check_type', '')}",
                "name_display": redact_text(name, address),  # ``name`` is what positions and lines go by
                "address": safe_address(address),
                "check_type": str(target.get("check_type") or "ping").lower(),
                "device_role": str(target.get("device_role") or "other"),
                "group": str(target.get("group") or "默认"),
                "parent": str(target.get("parent") or "").strip(),
                "x": float(pos["x"]),
                "y": float(pos["y"]),
                "state": visual_state,
                "latency": latency,
                "error_msg": redact_text(str(snap.get("error_msg") or ""), address),
                "detail": redact_text(str(snap.get("detail") or ""), address),
                "down_ancestor": down_ancestor or "",
                "asset_tag": str(target.get("asset_tag") or ""),
                "location": str(target.get("location") or ""),
                "owner": str(target.get("owner") or ""),
            }
        )

    edges: list[dict[str, Any]] = []
    for name, target in targets_by_name.items():
        parent = str(target.get("parent") or "").strip()
        if not parent or parent not in targets_by_name or parent == name:
            continue
        p_state = node_state_map.get(parent, "unknown")
        c_state = node_state_map.get(name, "unknown")
        if c_state == "impacted" or p_state in {"down", "impacted"}:
            edge_state = "impacted"
        elif c_state == "down":
            edge_state = "down"
        elif p_state in {"up", "slow"} and c_state in {"up", "slow"}:
            edge_state = "up"
        else:
            edge_state = "unknown"
        edges.append(
            {
                "source": parent,
                "target": name,
                "state": edge_state,
                "label": redact_text(_extract_uplink_label(str(target.get("notes") or "")), target.get("address")),
            }
        )

    counts = {
        "total": len(nodes),
        "up": sum(1 for n in nodes if n["state"] in {"up", "slow"}),
        "down": sum(1 for n in nodes if n["state"] == "down"),
        "impacted": sum(1 for n in nodes if n["state"] == "impacted"),
        "edges": len(edges),
    }
    return {"nodes": nodes, "edges": edges, "counts": counts}


def _would_create_cycle(parent_map: dict[str, str], child: str, new_parent: str) -> bool:
    if child == new_parent:
        return True
    cur = new_parent
    visited = {child}
    while cur:
        if cur in visited:
            return True
        visited.add(cur)
        cur = parent_map.get(cur, "")
    return False


def apply_lldp_suggestions(
    targets: list[dict[str, Any]],
    selected: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Apply confirmed LLDP uplink suggestions into targets without introducing cycles."""
    updated = [dict(t) for t in targets]
    by_name = {str(t.get("name") or "").strip(): t for t in updated if str(t.get("name") or "").strip()}
    parent_map = {
        name: str(t.get("parent") or "").strip()
        for name, t in by_name.items()
    }
    applied = 0
    for item in selected:
        child = str(item.get("child") or "").strip()
        parent = str(item.get("suggested_parent") or "").strip()
        if not child or not parent or child not in by_name or parent not in by_name:
            continue
        if _would_create_cycle(parent_map, child, parent):
            continue
        target = by_name[child]
        target["parent"] = parent
        parent_map[child] = parent

        local_port = str(item.get("local_port") or "").strip()
        remote_port = str(item.get("remote_port") or "").strip()
        if local_port and local_port != "-":
            port_tag = f"上联口：{local_port} -> {parent}:{remote_port}" if remote_port and remote_port != "-" else f"上联口：{local_port} -> {parent}"
            existing_notes = str(target.get("notes") or "").strip()
            if port_tag not in existing_notes:
                target["notes"] = f"{existing_notes}\n{port_tag}".strip() if existing_notes else port_tag
        applied += 1
    return updated, applied
