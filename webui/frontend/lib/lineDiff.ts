import type { DiffLine } from "@/lib/types";

/** Largest DP table we fill; past it a block is shown as del-then-add. */
const MAX_CELLS = 250_000;

function splitLines(text: string): string[] {
  if (!text) return [];
  const lines = text.split("\n");
  // A trailing newline ends the last line, it does not start a new one.
  if (lines[lines.length - 1] === "") lines.pop();
  return lines;
}

function line(kind: DiffLine["kind"], text: string): DiffLine {
  // Line numbers stay null: a tool call carries only the matched snippet,
  // so there is no absolute position in the file to show.
  return { kind, old: null, new: null, text };
}

function diffMiddle(before: string[], after: string[]): DiffLine[] {
  const n = before.length;
  const m = after.length;
  if (n === 0) return after.map((text) => line("add", text));
  if (m === 0) return before.map((text) => line("del", text));
  if (n * m > MAX_CELLS) {
    return [
      ...before.map((text) => line("del", text)),
      ...after.map((text) => line("add", text)),
    ];
  }

  // table[i][j] = LCS length of before[i:] and after[j:].
  const width = m + 1;
  const table = new Int32Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i -= 1) {
    const row = i * width;
    for (let j = m - 1; j >= 0; j -= 1) {
      table[row + j] =
        before[i] === after[j]
          ? table[row + width + j + 1] + 1
          : Math.max(table[row + width + j], table[row + j + 1]);
    }
  }

  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    const row = i * width;
    if (before[i] === after[j]) {
      out.push(line("ctx", before[i]));
      i += 1;
      j += 1;
    } else if (table[row + width + j] >= table[row + j + 1]) {
      out.push(line("del", before[i]));
      i += 1;
    } else {
      out.push(line("add", after[j]));
      j += 1;
    }
  }
  while (i < n) out.push(line("del", before[i++]));
  while (j < m) out.push(line("add", after[j++]));
  return out;
}

/**
 * Line-level diff of two text snippets, in unified order.
 *
 * Shared leading and trailing lines are emitted as context, so the result
 * reads like a hunk of a file diff.  ``toSplitRows`` turns it into the
 * side-by-side rows the diff views render.
 */
export function diffLines(before: string, after: string): DiffLine[] {
  const oldLines = splitLines(before);
  const newLines = splitLines(after);

  let start = 0;
  while (
    start < oldLines.length &&
    start < newLines.length &&
    oldLines[start] === newLines[start]
  ) {
    start += 1;
  }
  let endOld = oldLines.length;
  let endNew = newLines.length;
  while (
    endOld > start &&
    endNew > start &&
    oldLines[endOld - 1] === newLines[endNew - 1]
  ) {
    endOld -= 1;
    endNew -= 1;
  }

  const out: DiffLine[] = [];
  for (let index = 0; index < start; index += 1) {
    out.push(line("ctx", oldLines[index]));
  }
  out.push(
    ...diffMiddle(oldLines.slice(start, endOld), newLines.slice(start, endNew)),
  );
  for (let index = endOld; index < oldLines.length; index += 1) {
    out.push(line("ctx", oldLines[index]));
  }
  return out;
}
