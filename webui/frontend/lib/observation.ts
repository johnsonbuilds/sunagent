import type { ObsLatency, Ratio } from "@/lib/types";

/** Every formatter renders "no sample" as an em dash, never as a zero. */
export const NO_VALUE = "—";

export function formatRatio(value: Ratio | undefined, digits = 0): string {
  if (value === null || value === undefined) return NO_VALUE;
  return `${(value * 100).toFixed(digits)}%`;
}

export function formatCount(value: number | null | undefined): string {
  if (value === null || value === undefined) return NO_VALUE;
  return value.toLocaleString();
}

export function formatTokens(value: number | null | undefined): string {
  if (value === null || value === undefined) return NO_VALUE;
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 10_000) return `${(value / 1_000).toFixed(1)}k`;
  return Math.round(value).toString();
}

export function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined) return NO_VALUE;
  if (value >= 600_000) return `${(value / 60_000).toFixed(1)}m`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}s`;
  return `${Math.round(value)}ms`;
}

export function formatBytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return NO_VALUE;
  if (value >= 1_073_741_824) return `${(value / 1_073_741_824).toFixed(1)}GB`;
  if (value >= 1_048_576) return `${(value / 1_048_576).toFixed(1)}MB`;
  if (value >= 1_024) return `${(value / 1_024).toFixed(1)}kB`;
  return `${Math.round(value)}B`;
}

export function formatDayTime(epoch: number | null | undefined): string {
  if (!epoch) return NO_VALUE;
  const date = new Date(epoch * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** A run id is long enough that a table only has room for its tail. */
export function shortRunId(runId: string): string {
  return runId.length > 12 ? `…${runId.slice(-8)}` : runId;
}

export const OBS_RANGES = ["24h", "7d", "30d", "90d", "all"] as const;

export const OBS_ORIGINS = ["webui", "cli", "harbor"] as const;

/** Where a session's wall time went, in the order the bar draws it. */
const TIME_SEGMENTS = [
  { key: "llm", tone: "llm" },
  { key: "tool", tone: "tool" },
  { key: "summarizer", tone: "summary" },
  { key: "overhead", tone: "overhead" },
] as const;

export interface TimeShare {
  key: string;
  tone: string;
  value: number;
  /** Fraction of the run time, 0…1; ``0`` when nothing was spent. */
  share: number;
}

/** Split ``duration_ms`` into LLM / tool / summarizer / overhead shares. */
export function timeShares(latency: ObsLatency, duration: number): TimeShare[] {
  const total = duration > 0 ? duration : 0;
  return TIME_SEGMENTS.map(({ key, tone }) => {
    const value = Math.max(0, latency[key as keyof ObsLatency] ?? 0);
    return { key, tone, value, share: total > 0 ? value / total : 0 };
  });
}
