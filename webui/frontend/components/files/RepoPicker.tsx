"use client";

import { useI18n } from "@/lib/i18n";
import type { WorkspaceRepo } from "@/lib/types";

export default function RepoPicker({
  repos,
  value,
  loading,
  liveCount,
  changesLabel,
  onChange,
}: {
  repos: WorkspaceRepo[];
  value: string | null;
  loading: boolean;
  liveCount: number | null;
  changesLabel: string;
  onChange: (repo: string) => void;
}) {
  const { t } = useI18n();
  const label = (repo: WorkspaceRepo) => {
    const count =
      repo.path === value && liveCount !== null
        ? liveCount
        : repo.counts.total;
    return `${repo.name} · ${repo.branch ?? "—"} · ${count} · ${changesLabel}`;
  };

  return (
    <label className="files-repo-picker">
      <select
        aria-label={t("filesRepoLabel")}
        value={value ?? ""}
        disabled={loading}
        onChange={(event) => onChange(event.target.value)}
      >
        {repos.map((repo) => (
          <option key={repo.path} value={repo.path}>
            {label(repo)}
          </option>
        ))}
      </select>
    </label>
  );
}
