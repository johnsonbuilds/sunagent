"use client";

import { BranchIcon } from "@/components/Icons";
import { useI18n } from "@/lib/i18n";
import type { WorkspaceRepo } from "@/lib/types";

function optionLabel(repo: WorkspaceRepo): string {
  const branch = repo.branch ?? "—";
  return `${repo.name} · ${branch} · ${repo.counts.total}`;
}

export default function RepoPicker({
  repos,
  value,
  loading,
  onChange,
}: {
  repos: WorkspaceRepo[];
  value: string | null;
  loading: boolean;
  onChange: (repo: string) => void;
}) {
  const { t } = useI18n();
  return (
    <label className="files-repo-picker">
      <BranchIcon />
      <select
        aria-label={t("filesRepoLabel")}
        value={value ?? ""}
        disabled={loading}
        onChange={(event) => onChange(event.target.value)}
      >
        {repos.map((repo) => (
          <option key={repo.path} value={repo.path}>
            {optionLabel(repo)}
          </option>
        ))}
      </select>
    </label>
  );
}
