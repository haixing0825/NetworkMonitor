export interface TopoNode {
  /** Authoritative target key (or LAN check_id) returned by backend; preferred over legacy name|address|check_type. */
  key?: string;
  name: string;
  address: string;
  check_type: string;
  state: string;
  x: number;
  y: number;
  parent?: string;
  latency?: number | null;
  error_msg?: string;
  down_ancestor?: string;
  group?: string;
  [field: string]: unknown;
}
export interface TopoEdge { source: string; target: string; state: string; label?: string }
export interface TopoGraph { nodes: TopoNode[]; edges: TopoEdge[]; counts?: Record<string, number> }

// Shape + colour double encoding, mirroring NmStatusBadge (spec §7.2).
const NODE_STYLE: Record<string, { symbol: string; color: string; border?: string; label: string }> = {
  up: { symbol: "circle", color: "#248A3D", label: "正常" },
  slow: { symbol: "triangle", color: "#B25000", label: "变慢" },
  down: { symbol: "rect", color: "#D70015", label: "故障" },
  impacted: { symbol: "roundRect", color: "#6E56CF", label: "受上游影响" },
  unknown: { symbol: "emptyCircle", color: "#8E8E93", label: "等待结果" },
  disabled: { symbol: "emptyCircle", color: "#C7C7CC", label: "已停用" },
};
const EDGE_STYLE: Record<string, { color: string; type: "solid" | "dashed"; width: number }> = {
  up: { color: "rgba(0,0,0,0.22)", type: "solid", width: 1.4 },
  down: { color: "#D70015", type: "dashed", width: 2 },
  impacted: { color: "#6E56CF", type: "dashed", width: 1.6 },
  unknown: { color: "rgba(0,0,0,0.14)", type: "solid", width: 1.2 },
};

export function nodeStateLabel(state: string): string {
  return (NODE_STYLE[state] ?? NODE_STYLE.unknown).label;
}

export function targetKeyOf(node: Pick<TopoNode, "key" | "name" | "address" | "check_type">): string {
  if (typeof node.key === "string" && node.key.trim()) return node.key.trim();
  return `${node.name}|${node.address}|${node.check_type}`;
}

export function buildGraphSeries(graph: TopoGraph, options: { draggable: boolean }) {
  const data = graph.nodes.map((n) => {
    const s = NODE_STYLE[n.state] ?? NODE_STYLE.unknown;
    const big = n.state === "down";
    return {
      name: n.name,
      x: n.x,
      y: n.y,
      symbol: s.symbol,
      symbolSize: big ? 22 : n.state === "slow" ? 20 : 16,
      itemStyle: { color: s.color, borderColor: s.border ?? "#FFFFFF", borderWidth: s.border ? 1.6 : 2, shadowBlur: big ? 10 : 0, shadowColor: "rgba(215,0,21,0.35)" },
      label: { show: true, position: "bottom" as const, color: n.state === "down" ? "#D70015" : "#1D1D1F", fontWeight: n.state === "down" ? 700 : 500, fontSize: 12 },
      value: n.state,
    };
  });
  const links = graph.edges.map((e) => {
    const s = EDGE_STYLE[e.state] ?? EDGE_STYLE.unknown;
    return {
      source: e.source,
      target: e.target,
      lineStyle: { color: s.color, type: s.type, width: s.width, curveness: 0 },
      label: e.label ? { show: true, formatter: e.label, fontSize: 12, color: "#6E6E73" } : undefined,
    };
  });
  return {
    type: "graph" as const,
    layout: "none" as const,
    roam: true,
    draggable: options.draggable,
    data,
    links,
    edgeSymbol: ["none", "arrow"] as [string, string],
    edgeSymbolSize: 6,
    emphasis: { focus: "adjacency" as const, lineStyle: { width: 2.4 } },
    labelLayout: { hideOverlap: true },
  };
}

const HTML_ESCAPES: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
export function escapeHtml(value: unknown): string {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]!);
}

export interface TooltipParams { dataType?: string; name?: string; data?: { source?: string; target?: string } }

/** ECharts renders tooltip strings as HTML: every user-controlled value is escaped here. */
export function topologyTooltip(graph: TopoGraph | null, params: TooltipParams): string {
  if (params.dataType === "edge") return `${escapeHtml(params.data?.source)} → ${escapeHtml(params.data?.target)}`;
  const node = graph?.nodes.find((n) => n.name === params.name);
  if (!node) return "";
  const latency = node.latency == null ? "—" : `${node.latency} ms`;
  const lines = [`<strong>${escapeHtml(node.name)}</strong>`, escapeHtml(node.address), `${nodeStateLabel(node.state)} · ${escapeHtml(latency)}`];
  if (node.down_ancestor) lines.push(`受上游「${escapeHtml(node.down_ancestor)}」影响`);
  else if (node.error_msg) lines.push(escapeHtml(node.error_msg));
  return lines.join("<br/>");
}
