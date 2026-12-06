"use client";

import { RefreshIcon } from "@/components/Icons";
import RepoPicker from "@/components/files/RepoPicker";
import { basename } from "@/lib/files";
import { useI18n } from "@/lib/i18n";
import type { WorkspaceRepo } from "@/lib/types";

export default function FilesToolbar({
  root,
  tab,
  repos,
  repo,
  reposLoading,
  refreshing,
  includeIgnored,
  hiddenIgnored,
  onSelectRepo,
  onRefresh,
  onToggleIgnored,
  onExpandAll,
  onCollapseAll,
}: {
  root: string | null;
  tab: "files" | "changes";
  repos: WorkspaceRepo[];
  repo: string | null;
  reposLoading: boolean;
  refreshing: boolean;
  includeIgnored: boolean;
  hiddenIgnored: number;
  onSelectRepo: (repo: string) => void;
  onRefresh: () => void;
  onToggleIgnored: () => void;
  onExpandAll: () => void;
  onCollapseAll: () => void;
}) {
  const { t } = useI18n();
  const label = root ? basename(root) || root : t("filesWorkspaceRoot");

  return (
    <div className="files-actions">
      {tab === "changes" && repos.length > 0 ? (
        <RepoPicker
          repos={repos}
          value={repo}
          loading={reposLoading}
          onChange={onSelectRepo}
        />
      ) : (
        <span className="files-root" title={root ?? undefined}>
          {label}
        </span>
      )}
      {tab === "files" ? (
        <button
          type="button"
          className={`files-btn files-ignored-toggle${
            includeIgnored ? " is-on" : ""
          }`}
          onClick={onToggleIgnored}
          title={
            includeIgnored ? t("filesHideIgnored") : t("filesShowIgnored")
          }
        >
          {includeIgnored ? t("filesHideIgnored") : t("filesShowIgnored")}
          {!includeIgnored && hiddenIgnored > 0 ? (
            <span className="files-hidden-count">
              {t("filesHiddenIgnored", { count: hiddenIgnored })}
            </span>
          ) : null}
        </button>
      ) : (
        <>
          <button type="button" className="files-btn" onClick={onExpandAll}>
            {t("filesExpandAll")}
          </button>
          <button type="button" className="files-btn" onClick={onCollapseAll}>
            {t("filesCollapseAll")}
          </button>
        </>
      )}
      <button
        type="button"
        className={`files-icon-btn${refreshing ? " is-busy" : ""}`}
        title={t("filesRefresh")}
        aria-label={t("filesRefresh")}
        onClick={onRefresh}
      >
        <RefreshIcon />
      </button>
    </div>
  );
}
