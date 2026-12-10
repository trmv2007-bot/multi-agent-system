/* Small formatters. One place for the words, times and counts the UI reuses. */

export const VERDICTS = [
  "supported",
  "contradicted",
  "insufficient_evidence",
  "ambiguous",
  "unvalidated",
];

const MARKS = {
  supported: "✓",
  contradicted: "✗",
  insufficient_evidence: "–",
  ambiguous: "≈",
  unvalidated: "…",
};

const VERDICT_WORDS = {
  supported: "supported",
  contradicted: "contradicted",
  insufficient_evidence: "insufficient evidence",
  ambiguous: "ambiguous",
  unvalidated: "unvalidated",
};

const STATUS_WORDS = {
  queued: "queued",
  running: "running",
  succeeded: "finished",
  failed: "failed",
  cancelled: "cancelled",
  interrupted: "interrupted",
};

export function mark(verdict) {
  return MARKS[verdict] ?? "·";
}

export function verdictWord(verdict) {
  return VERDICT_WORDS[verdict] ?? String(verdict ?? "");
}

export function statusWord(status) {
  return STATUS_WORDS[status] ?? String(status ?? "");
}

export function isTerminal(status) {
  return status === "succeeded" || status === "failed" || status === "cancelled" || status === "interrupted";
}

export function isLive(status) {
  return status === "queued" || status === "running";
}

export function count(n, one, many) {
  return `${n} ${n === 1 ? one : many ?? `${one}s`}`;
}

export function elapsed(ms) {
  const value = Math.max(0, Number(ms) || 0);
  if (value < 10_000) return `${(value / 1000).toFixed(1)}s`;
  const seconds = Math.round(value / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (minutes < 60) return `${minutes}m ${String(rest).padStart(2, "0")}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${String(minutes % 60).padStart(2, "0")}m`;
}

export function since(startedAt, now = Date.now()) {
  const start = Date.parse(startedAt);
  if (!Number.isFinite(start)) return 0;
  return Math.max(0, now - start);
}

export function clock(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function ago(iso, now = Date.now()) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const diff = Math.max(0, now - date.getTime());
  if (diff < 45_000) return "just now";
  if (diff < 3_600_000) return `${Math.round(diff / 60_000)}m ago`;
  if (diff < 86_400_000) return `${Math.round(diff / 3_600_000)}h ago`;
  if (diff < 604_800_000) return `${Math.round(diff / 86_400_000)}d ago`;
  return date.toLocaleDateString(undefined, { day: "numeric", month: "short" });
}

export function chars(n) {
  const value = Math.max(0, Number(n) || 0);
  if (value < 10_000) return `${value.toLocaleString()} chars`;
  return `${(value / 1000).toFixed(1)}k chars`;
}

export function truncate(text, max = 120) {
  const value = String(text ?? "").replace(/\s+/g, " ").trim();
  return value.length > max ? `${value.slice(0, max - 1)}…` : value;
}

export function displays(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    return parsed.host + parsed.pathname;
  } catch {
    return "";
  }
}

export function breadthLine(breadth) {
  if (!breadth || typeof breadth !== "object") return "";
  const status = String(breadth.status ?? "");
  if (status === "disabled" || status === "not_needed") return "";
  if (status === "skipped") {
    return `widened the search: skipped (${breadth.skipped_reason || "no reason"})`;
  }
  if (status === "no_new_sources") return "widened the search: nothing new";
  const pages = Math.max(0, Number(breadth.fetched) || 0);
  const claims = Math.max(0, Number(breadth.new_claims) || 0);
  return `widened the search: ${pages} ${pages === 1 ? "page" : "pages"}, ${claims} new ${claims === 1 ? "claim" : "claims"}`;
}

export function host(url) {
  try {
    return new URL(url).host;
  } catch {
    return "";
  }
}

export function href(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    return parsed.href;
  } catch {
    return "";
  }
}

export function searchLine(search) {
  if (!search || typeof search !== "object") return "";
  const queries = Array.isArray(search.queries) ? search.queries : [];
  if (!queries.length) return "";
  const bits = [];
  const served = (Array.isArray(search.providers) ? search.providers : [])
    .filter((item) => Number(item.served) > 0)
    .map((item) => `${item.provider} ${item.served}`);
  if (served.length) bits.push(`search: ${served.join(", ")}`);
  const rotations = Math.max(0, Number(search.rotations) || 0);
  if (rotations > 0) {
    bits.push(`${rotations} provider rotation${rotations === 1 ? "" : "s"}`);
  }
  const blocked = Math.max(0, Number(search.unavailable) || 0);
  if (blocked > 0) bits.push(`${blocked} blocked`);
  return bits.join(" · ");
}
