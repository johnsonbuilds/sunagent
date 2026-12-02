"use client";

import { formatCount, formatMs, formatRatio } from "@/lib/observation";
import { useI18n } from "@/lib/i18n";
import type { ObsToolRow } from "@/lib/types";

interface ToolTableProps {
  rows: ObsToolRow[];
}

/** One row per tool: how often it ran, how often it failed and what it cost. */
export default function ToolTable({ rows }: ToolTableProps) {
  const { t } = useI18n();
  if (rows.length === 0) {
    return <div className="obs-chart-empty">{t("obsToolsEmpty")}</div>;
  }
  return (
    <table className="obs-table obs-table-compact">
      <thead>
        <tr>
          <th>{t("obsToolColTool")}</th>
          <th className="obs-num">{t("obsToolColCalls")}</th>
          <th className="obs-num">{t("obsToolColErrors")}</th>
          <th className="obs-num">{t("obsToolColRate")}</th>
          <th className="obs-num">{t("obsToolColTime")}</th>
          <th>{t("obsToolColKinds")}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => (
          <tr key={row.tool}>
            <td className="obs-mono">{row.tool}</td>
            <td className="obs-num">{formatCount(row.calls)}</td>
            <td className={`obs-num${row.errors > 0 ? " bad" : ""}`}>
              {formatCount(row.errors)}
            </td>
            <td className={`obs-num${row.errors > 0 ? " bad" : ""}`}>
              {formatRatio(row.error_rate)}
            </td>
            <td className="obs-num">{formatMs(row.total_ms)}</td>
            <td className="obs-kinds">
              {row.error_kinds.length === 0
                ? "—"
                : row.error_kinds
                    .map((kind) => `${kind.kind} ×${kind.count}`)
                    .join(", ")}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
