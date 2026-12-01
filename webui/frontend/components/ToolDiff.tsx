"use client";

import { useEffect, useMemo, useState } from "react";

import { markRanges, markText } from "@/lib/diffMark";
import { highlightLanguage } from "@/lib/fileIcons";
import { toSplitRows, type SplitRow } from "@/lib/files";
import { highlightLine } from "@/lib/highlight";
import { useI18n } from "@/lib/i18n";
import { diffLines } from "@/lib/lineDiff";
import type { DiffLine } from "@/lib/types";
import { wordDiff, type DiffRange } from "@/lib/wordDiff";

/** One ``{old_text, new_text}`` pair of an edit tool call. */
export interface ToolEdit {
  old_text: string;
  new_text: string;
}

/** Diff lines rendered per card; the rest is reported as a note. */
const MAX_LINES = 400;

/** Same ceiling as the files page: past it lines stay plain. */
const MAX_HIGHLIGHT_LINES = 2000;

/** Token cells spent on intra-line word diffs per card. */
const WORD_DIFF_BUDGET = 200_000;

interface Hunk {
  rows: SplitRow[];
  /** Lines this hunk lost to the card's line budget. */
  dropped: number;
}

function buildHunks(edits: ToolEdit[]): Hunk[] {
  const hunks: Hunk[] = [];
  let budget = MAX_LINES;
  for (const edit of edits) {
    const lines = diffLines(edit.old_text, edit.new_text);
    const kept = lines.slice(0, Math.max(budget, 0));
    budget -= kept.length;
    hunks.push({
      rows: toSplitRows(kept),
      dropped: lines.length - kept.length,
    });
  }
  return hunks;
}

/** Changed character ranges for every line that has a counterpart. */
function collectMarks(hunks: Hunk[]): Map<DiffLine, DiffRange[]> {
  const marks = new Map<DiffLine, DiffRange[]>();
  let budget = WORD_DIFF_BUDGET;
  for (const hunk of hunks) {
    for (const row of hunk.rows) {
      if (budget <= 0) return marks;
      if (!row.left || !row.right) continue;
      if (row.left.kind !== "del" || row.right.kind !== "add") continue;
      const outcome = wordDiff(row.left.text, row.right.text);
      budget -= outcome.cost;
      if (outcome.old && outcome.old.length > 0) {
        marks.set(row.left, outcome.old);
      }
      if (outcome.new && outcome.new.length > 0) {
        marks.set(row.right, outcome.new);
      }
    }
  }
  return marks;
}

/** Every distinct line of the diff, so each is decorated once. */
function uniqueLines(hunks: Hunk[]): DiffLine[] {
  const seen = new Set<DiffLine>();
  for (const hunk of hunks) {
    for (const row of hunk.rows) {
      if (row.left) seen.add(row.left);
      if (row.right) seen.add(row.right);
    }
  }
  return [...seen];
}

function Side({ line, html }: { line: DiffLine | null; html?: string }) {
  const tone = line ? line.kind : "empty";
  if (html) {
    return (
      <span
        className={`tool-diff-cell kind-${tone}`}
        dangerouslySetInnerHTML={{ __html: html }}
      />
    );
  }
  return (
    <span className={`tool-diff-cell kind-${tone}`}>
      {line ? line.text || "\u00a0" : ""}
    </span>
  );
}

/**
 * Side-by-side diff of an edit tool call, built from the call's own
 * ``old_text``/``new_text`` pairs — no file read, no line numbers.
 */
export default function ToolDiff({
  path,
  edits,
}: {
  path: string;
  edits: ToolEdit[];
}) {
  const { t } = useI18n();
  const language = useMemo(() => highlightLanguage(path), [path]);
  const hunks = useMemo(() => buildHunks(edits), [edits]);
  const lines = useMemo(() => uniqueLines(hunks), [hunks]);
  const [decorated, setDecorated] = useState<Map<DiffLine, string> | null>(null);

  useEffect(() => {
    let cancelled = false;
    setDecorated(null);
    const canHighlight = language !== null && lines.length <= MAX_HIGHLIGHT_LINES;
    const marks = collectMarks(hunks);

    void (async () => {
      const result = new Map<DiffLine, string>();
      for (const line of lines) {
        if (line.kind === "note" || !line.text) continue;
        let html: string | null = null;
        if (canHighlight && language) {
          html = await highlightLine(line.text, language);
          if (cancelled) return;
        }
        const ranges = marks.get(line);
        if (ranges && ranges.length > 0) {
          html = html ? markRanges(html, ranges) : markText(line.text, ranges);
        }
        if (html !== null) result.set(line, html);
      }
      if (!cancelled) setDecorated(result);
    })();

    return () => {
      cancelled = true;
    };
  }, [hunks, lines, language]);

  return (
    <div className="tool-diff-scroll">
      <div className="tool-diff">
        {hunks.map((hunk, index) => (
          <section className="tool-diff-hunk" key={index}>
            {edits.length > 1 ? (
              <div className="tool-diff-head">
                {t("toolDiffEdit", { index: index + 1, total: edits.length })}
              </div>
            ) : null}
            {hunk.rows.map((row, position) =>
              row.kind === "note" ? (
                <div className="tool-diff-note" key={position}>
                  {row.note}
                </div>
              ) : (
                <div className={`tool-diff-row kind-${row.kind}`} key={position}>
                  <Side
                    line={row.left}
                    html={row.left ? decorated?.get(row.left) : undefined}
                  />
                  <Side
                    line={row.right}
                    html={row.right ? decorated?.get(row.right) : undefined}
                  />
                </div>
              ),
            )}
            {hunk.dropped > 0 ? (
              <div className="tool-diff-note">
                {t("toolDiffTruncated", { count: hunk.dropped })}
              </div>
            ) : null}
          </section>
        ))}
      </div>
    </div>
  );
}
