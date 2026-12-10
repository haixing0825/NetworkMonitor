/** Host part of a target address: URL hostname, "host:port" → host, bare IPv6 kept. */
export function extractHost(address: string): string {
  const raw = String(address || "").trim();
  if (!raw) return "";
  if (raw.includes("://")) {
    try {
      return new URL(raw).hostname.replace(/^\[|\]$/g, "");
    } catch {
      return "";
    }
  }
  const bracketed = raw.match(/^\[([^\]]+)\](?::\d+)?$/);
  if (bracketed) return bracketed[1];
  const parts = raw.split(":");
  if (parts.length === 2) return parts[0];
  return raw;
}
