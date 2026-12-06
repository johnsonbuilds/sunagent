"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { BranchIcon } from "@/components/Icons";
import ChangesTree from "@/components/files/ChangesTree";
import DiffView, { type DiffStyle } from "@/components/files/DiffView";
import FilesTabs, { type FilesTabId } from "@/components/files/FilesTabs";
import FilesToolbar from "@/components/files/FilesToolbar";
import FileTree from "@/components/files/FileTree";
import FilePreview from "@/components/files/FilePreview";
import RepoPicker from "@/components/files/RepoPicker";
import { useShell } from "@/components/shell/AppShell";
import {
  ancestorDirs,
  buildChangeTree,
  changeTreeDirs,
  dirname,
  indexChanges,
  repoForPath,
} from "@/lib/files";
import { useI18n } from "@/lib/i18n";
import { useToast } from "@/lib/stores/toast";
import {
  useChanges,
  useFileDiff,
  useFilePreview,
  useFileTree,
  useRepos,
} from "@/lib/useFiles";
import type { ChangeEntry, WorkspaceEntry } from "@/lib/types";

const REPO_STORAGE_KEY = "sunagent.repo";

function readLocation(): { tab: FilesTabId; path: string; repo: string | null } {
  const params = new URLSearchParams(window.location.search);
  return {
    tab: params.get("tab") === "changes" ? "changes" : "files",
    path: params.get("path") ?? "",
    repo: params.has("repo") ? params.get("repo") ?? "" : null,
  };
}

function filesUrl(
  tab: FilesTabId,
  path: string,
  repo: string | null,
): string {
  const params = new URLSearchParams();
  if (tab !== "files") params.set("tab", tab);
  if (path) params.set("path", path);
  if (repo !== null) params.set("repo", repo);
  const query = params.toString();
  return query ? `${window.location.pathname}?${query}` : window.location.pathname;
}

function writeHistory(
  mode: "push" | "replace",
  nextTab: FilesTabId,
  path: string,
  repo: string | null,
): void {
  const url = filesUrl(nextTab, path, repo);
  const current = `${window.location.pathname}${window.location.search}`;
  if (current === url) return;
  if (mode === "push") window.history.pushState(null, "", url);
  else window.history.replaceState(null, "", url);
}

function readStoredRepo(): string | null {
  try {
    return window.localStorage.getItem(REPO_STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeStoredRepo(repo: string | null): void {
  try {
    if (repo === null) window.localStorage.removeItem(REPO_STORAGE_KEY);
    else window.localStorage.setItem(REPO_STORAGE_KEY, repo);
  } catch {
    /* private mode */
  }
}

export default function FilesPage() {
  const { t } = useI18n();
  const { showToast } = useToast();
  const shell = useShell();

  const [tab, setTab] = useState<FilesTabId>("files");
  const [includeIgnored, setIncludeIgnored] = useState(false);
  const [filesPath, setFilesPath] = useState("");
  const [selectedFile, setSelectedFile] = useState("");
  const [protectedPath, setProtectedPath] = useState("");
  const [changesPath, setChangesPath] = useState("");
  const [diffProtected, setDiffProtected] = useState("");
  const [changeExpanded, setChangeExpanded] = useState<string[]>([]);
  const [previewVersion, setPreviewVersion] = useState(0);
  const [diffVersion, setDiffVersion] = useState(0);
  const [diffStyle, setDiffStyleState] = useState<DiffStyle>("unified");
  const [repo, setRepo] = useState<string | null>(null);
  // A picker/URL choice is explicit; a default derived from storage or
  // activity is not, so switching tabs may follow the file being viewed.
  const repoPinned = useRef(false);

  const repos = useRepos();
  const repoList = useMemo(() => repos.data?.repos ?? [], [repos.data]);
  const hasRepos = repoList.length > 0;
  // Wait for discovery before asking for changes, and never query a
  // sandbox root that is not a repository when repositories exist.
  const changesEnabled = repos.data !== null && (!hasRepos || repo !== null);

  const tree = useFileTree(includeIgnored);
  const changes = useChanges(repo, changesEnabled);
  const preview = useFilePreview(selectedFile || null, previewVersion);

  const changeEntry = useMemo<ChangeEntry | null>(() => {
    if (!changesPath) return null;
    return (
      changes.data?.entries.find((entry) => entry.path === changesPath) ?? null
    );
  }, [changes.data, changesPath]);

  const diff = useFileDiff(
    diffProtected ? null : changesPath || null,
    changeEntry?.old_path ?? null,
    diffVersion,
  );

  const changeNodes = useMemo(
    () => buildChangeTree(changes.data?.entries ?? []),
    [changes.data],
  );
  const changeIndex = useMemo(
    () => indexChanges(changes.data?.entries ?? []),
    [changes.data],
  );

  const applyRepo = useCallback((next: string | null) => {
    setRepo(next);
    writeStoredRepo(next);
  }, []);

  const openFilesPath = useCallback(
    async (path: string) => {
      if (!path) {
        setFilesPath("");
        setSelectedFile("");
        setProtectedPath("");
        return;
      }
      const parent = dirname(path);
      const entries = await tree.loadDir(parent);
      const entry = entries?.find((item) => item.path === path);
      if (entry?.type === "dir") {
        await tree.expandTo(path);
        setFilesPath(path);
        setSelectedFile("");
        setProtectedPath("");
        return;
      }
      await tree.expandTo(parent);
      setFilesPath(path);
      setSelectedFile(entry?.protected ? "" : path);
      setProtectedPath(entry?.protected ? path : "");
    },
    [tree],
  );

  useEffect(() => {
    try {
      const stored = window.localStorage.getItem("sunagent.diffStyle");
      if (stored === "split" || stored === "unified") {
        setDiffStyleState(stored);
      }
    } catch {
      /* private mode */
    }
  }, []);

  // Apply the URL once, then keep the browser history in step by hand
  // (the static export has no searchParams hook available during export).
  useEffect(() => {
    const initial = readLocation();
    setTab(initial.tab);
    repoPinned.current = initial.repo !== null;
    if (initial.repo !== null) applyRepo(initial.repo);
    if (initial.tab === "files") {
      void openFilesPath(initial.path);
    } else {
      setChangesPath(initial.path);
      setDiffProtected("");
      if (initial.path) setChangeExpanded(ancestorDirs(initial.path));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const onPopState = () => {
      const next = readLocation();
      setTab(next.tab);
      repoPinned.current = next.repo !== null;
      if (next.repo !== null) applyRepo(next.repo);
      else setRepo(null);
      if (next.tab === "files") {
        void openFilesPath(next.path);
      } else {
        setChangesPath(next.path);
        setDiffProtected("");
        setChangeExpanded(next.path ? ancestorDirs(next.path) : []);
      }
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [openFilesPath, applyRepo]);

  // Pick a repository once discovery has run: the URL wins, then the
  // file being viewed, then the last choice, then the only / active one.
  useEffect(() => {
    const data = repos.data;
    if (!data) return;
    const available = data.repos;
    // No repositories and no selection: nothing to derive, and re-running
    // on every file click would only clear the changes tree state.
    if (available.length === 0 && repo === null) return;
    if (repo !== null && available.some((item) => item.path === repo)) {
      return;
    }
    const location = readLocation();
    const currentPath =
      tab === "changes"
        ? changesPath || location.path
        : selectedFile || filesPath || location.path;
    const fromFile = repoForPath(currentPath, available);
    const stored = readStoredRepo();
    const storedValid =
      stored !== null && available.some((item) => item.path === stored);
    let next: string | null = null;
    if (fromFile !== null) next = fromFile;
    else if (storedValid) next = stored;
    else if (available.length === 1) next = available[0].path;
    else if (available.length > 0) {
      next = (available.find((item) => item.counts.total > 0) ?? available[0]).path;
    }
    if (repo !== null && repo !== next) {
      repoPinned.current = false;
      showToast(t("filesRepoGone"), "info");
    }
    if (changesPath && repoForPath(changesPath, available) !== next) {
      setChangesPath("");
      setDiffProtected("");
    }
    setChangeExpanded([]);
    applyRepo(next);
  }, [
    repos.data,
    repo,
    tab,
    changesPath,
    selectedFile,
    filesPath,
    applyRepo,
    showToast,
    t,
  ]);

  // A failed changes request may mean the repository was deleted or
  // replaced; rediscover and fall back instead of leaving a dead picker.
  useEffect(() => {
    if (!changes.error || repo === null) return;
    let cancelled = false;
    void repos.refresh().then((next) => {
      if (cancelled || !next) return;
      if (!next.repos.some((item) => item.path === repo)) {
        repoPinned.current = false;
        showToast(t("filesRepoGone"), "info");
        applyRepo(null);
        setChangesPath("");
        setDiffProtected("");
        setChangeExpanded([]);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [changes.error, repo, repos.refresh, applyRepo, showToast, t]);

  useEffect(() => {
    if (changeEntry?.protected) setDiffProtected(changeEntry.path);
  }, [changeEntry]);

  // Entries are workspace-relative, so a selected repository adds one
  // leading directory to the tree.  Expand it and the selected file's
  // ancestors when the selection changes, without overriding a manual
  // collapse on later refreshes.
  const expandedFor = useRef<string | null>(null);
  useEffect(() => {
    if (tab !== "changes") return;
    const key = `${repo ?? ""}|${changesPath}`;
    if (expandedFor.current === key) return;
    expandedFor.current = key;
    setChangeExpanded((current) => {
      const next = new Set(current);
      if (repo) next.add(repo);
      for (const dir of ancestorDirs(changesPath)) next.add(dir);
      return [...next];
    });
  }, [tab, repo, changesPath]);

  const switchTab = (next: FilesTabId) => {
    if (next === tab) return;
    let nextRepo = repo;
    let nextPath = next === "files" ? filesPath : changesPath;
    if (next === "changes" && !repoPinned.current) {
      const fromFile = repoForPath(selectedFile || filesPath, repoList);
      if (fromFile !== null && fromFile !== repo) {
        nextRepo = fromFile;
        nextPath = "";
        applyRepo(fromFile);
        setChangesPath("");
        setDiffProtected("");
        setChangeExpanded([]);
      }
    }
    setTab(next);
    writeHistory("push", next, nextPath, nextRepo);
    if (next === "changes") {
      void repos.refresh();
      void changes.refresh(true);
      if (nextPath) setDiffVersion((value) => value + 1);
    }
  };

  const toggleDirectory = (path: string) => {
    tree.toggleDir(path);
    setFilesPath(path);
    setSelectedFile("");
    setProtectedPath("");
    writeHistory("replace", "files", path, repo);
  };

  const selectFile = (entry: WorkspaceEntry) => {
    setFilesPath(entry.path);
    setProtectedPath(entry.protected ? entry.path : "");
    setSelectedFile(entry.protected ? "" : entry.path);
    if (!entry.protected && selectedFile === entry.path) {
      setPreviewVersion((value) => value + 1);
    }
    writeHistory("replace", "files", entry.path, repo);
  };

  const setDiffStyle = (next: DiffStyle) => {
    setDiffStyleState(next);
    try {
      window.localStorage.setItem("sunagent.diffStyle", next);
    } catch {
      /* private mode */
    }
  };

  const selectChange = (entry: ChangeEntry) => {
    setChangesPath(entry.path);
    setDiffProtected(entry.protected ? entry.path : "");
    setChangeExpanded((current) => [
      ...new Set([...current, ...ancestorDirs(entry.path)]),
    ]);
    writeHistory("replace", "changes", entry.path, repo);
  };

  const selectRepo = (next: string) => {
    repoPinned.current = true;
    if (next === repo) return;
    applyRepo(next);
    setChangesPath("");
    setDiffProtected("");
    setChangeExpanded([]);
    writeHistory("replace", "changes", "", next);
  };

  const openRepoChanges = (next: string) => {
    repoPinned.current = true;
    applyRepo(next);
    setChangesPath("");
    setDiffProtected("");
    setChangeExpanded([]);
    setTab("changes");
    writeHistory("push", "changes", "", next);
    void repos.refresh();
    void changes.refresh();
  };

  const refresh = () => {
    if (tab === "files") {
      void tree.refreshVisible();
      if (selectedFile) setPreviewVersion((value) => value + 1);
      return;
    }
    void repos.refresh();
    void changes.refresh();
    if (changesPath) setDiffVersion((value) => value + 1);
  };

  const back = () => {
    if (tab === "files") {
      setSelectedFile("");
      setProtectedPath("");
      setFilesPath("");
      writeHistory("replace", "files", "", repo);
      return;
    }
    setChangesPath("");
    setDiffProtected("");
    writeHistory("replace", "changes", "", repo);
  };

  const openInFiles = () => {
    if (!changesPath) return;
    const path = changesPath;
    setTab("files");
    void openFilesPath(path).then(() => writeHistory("push", "files", path, repo));
  };

  const toggleIgnored = () => {
    setIncludeIgnored((value) => !value);
    setSelectedFile("");
    setProtectedPath("");
    setFilesPath("");
    writeHistory("replace", "files", "", repo);
  };

  const rootState = tree.dirs[""];
  const hiddenIgnored = rootState?.hiddenIgnored ?? 0;
  const narrowOpen =
    shell.narrow &&
    (tab === "files" ? selectedFile !== "" || protectedPath !== "" : changesPath !== "");

  const summary = changes.data;

  return (
    <div className="files-page">
      <header className="files-head">
        <FilesTabs
          tab={tab}
          changes={changes.data?.counts.total ?? 0}
          onChange={switchTab}
        />
        <FilesToolbar
          root={summary?.root ?? null}
          tab={tab}
          refreshing={
            tab === "files"
              ? tree.dirs[""]?.status === "loading"
              : repos.loading || changes.loading
          }
          includeIgnored={includeIgnored}
          hiddenIgnored={hiddenIgnored}
          onRefresh={refresh}
          onToggleIgnored={toggleIgnored}
          onExpandAll={() => setChangeExpanded(changeTreeDirs(changeNodes))}
          onCollapseAll={() => setChangeExpanded([])}
        />
      </header>

      <div className={`files-body${narrowOpen ? " is-narrow-open" : ""}`}>
        <aside className="files-tree-pane">
          {tab === "files" ? (
            <FileTree
              dirs={tree.dirs}
              expanded={tree.expanded}
              selected={selectedFile || protectedPath || null}
              changes={changeIndex}
              repos={repoList}
              onToggle={toggleDirectory}
              onSelect={selectFile}
              onRetry={(path) => void tree.loadDir(path, true)}
              onOpenRepo={openRepoChanges}
            />
          ) : (
            <>
              {repos.loading && !repos.data ? (
                <div className="files-pane-message">{t("filesLoading")}</div>
              ) : repos.error && !repos.data ? (
                <div className="files-pane-error">
                  <p>{repos.error}</p>
                  <button
                    type="button"
                    className="files-btn"
                    onClick={() => void repos.refresh()}
                  >
                    {t("filesRetry")}
                  </button>
                </div>
              ) : (
                <>
                  {summary || hasRepos ? (
                    <div className="files-changes-summary">
                      {hasRepos ? (
                        <RepoPicker
                          repos={repoList}
                          value={repo}
                          loading={repos.loading && !repos.data}
                          liveCount={
                            summary?.is_git ? summary.counts.total : null
                          }
                          changesLabel={t("filesTabChanges")}
                          onChange={selectRepo}
                        />
                      ) : (
                        <>
                          <span className="files-summary-branch">
                            <BranchIcon />
                            {summary?.is_git
                              ? summary.branch ?? "—"
                              : t("filesNoRepos")}
                          </span>
                          {summary?.is_git ? (
                            <span className="files-summary-counts">
                              {summary.counts.total} · {t("filesTabChanges")}
                            </span>
                          ) : null}
                        </>
                      )}
                      {summary?.ahead || summary?.behind ? (
                        <span className="files-summary-upstream">
                          {t("filesAheadBehind", {
                            ahead: summary.ahead,
                            behind: summary.behind,
                          })}
                        </span>
                      ) : null}
                      {changes.updatedAt ? (
                        <span className="files-summary-time">
                          {new Date(changes.updatedAt).toLocaleTimeString()}
                        </span>
                      ) : null}
                    </div>
                  ) : null}

                  {repo === null && hasRepos ? (
                    <div className="files-repo-list">
                      <p>{t("filesSelectRepo")}</p>
                      {repoList.map((item) => (
                        <button
                          key={item.path}
                          type="button"
                          className="files-repo-option"
                          onClick={() => selectRepo(item.path)}
                        >
                          <BranchIcon />
                          <span className="files-repo-option-name">
                            {item.name}
                          </span>
                          <span className="files-repo-option-meta">
                            {item.branch ?? "—"} · {item.counts.total}
                          </span>
                        </button>
                      ))}
                    </div>
                  ) : changes.loading && !changes.data ? (
                    <div className="files-pane-message">{t("filesLoading")}</div>
                  ) : changes.error && !changes.data ? (
                    <div className="files-pane-error">
                      <p>{changes.error}</p>
                      <button
                        type="button"
                        className="files-btn"
                        onClick={() => void changes.refresh()}
                      >
                        {t("filesRetry")}
                      </button>
                    </div>
                  ) : summary && !summary.is_git ? (
                    <div className="files-pane-empty">
                      <p>{t(hasRepos ? "filesSelectRepo" : "filesNoRepos")}</p>
                    </div>
                  ) : (
                    <>
                      {changes.error ? (
                        <div className="files-note is-warning">{changes.error}</div>
                      ) : null}
                      <ChangesTree
                        nodes={changeNodes}
                        expanded={changeExpanded}
                        selected={changesPath || null}
                        onRetry={() => void changes.refresh()}
                        onToggle={(path) =>
                          setChangeExpanded((current) =>
                            current.includes(path)
                              ? current.filter((item) => item !== path)
                              : [...current, path],
                          )
                        }
                        onSelect={selectChange}
                      />
                      {summary?.truncated ? (
                        <div className="files-note">
                          {t("filesChangesTruncated", {
                            count: summary.entries.length,
                          })}
                        </div>
                      ) : null}
                    </>
                  )}
                </>
              )}
            </>
          )}
        </aside>

        <section className="files-view-pane">
          {tab === "files" ? (
            <FilePreview
              path={selectedFile || protectedPath || null}
              data={protectedPath ? null : preview.data}
              loading={preview.loading}
              error={preview.error}
              changedOnDisk={preview.changedOnDisk}
              protectedPath={protectedPath || null}
              onBack={back}
              onRetry={() => setPreviewVersion((value) => value + 1)}
            />
          ) : (
            <DiffView
              path={changesPath || null}
              data={diff.data}
              entry={changeEntry}
              style={diffStyle}
              loading={diff.loading}
              error={diff.error}
              protectedPath={diffProtected || null}
              expanded={diff.expanded}
              expanding={diff.expanding}
              expandError={diff.expandError}
              onStyleChange={setDiffStyle}
              onExpand={() => diff.expand()}
              onCollapse={() => diff.collapse()}
              onRetry={() => setDiffVersion((value) => value + 1)}
              onBack={back}
              onOpenInFiles={openInFiles}
            />
          )}
        </section>
      </div>
    </div>
  );
}
