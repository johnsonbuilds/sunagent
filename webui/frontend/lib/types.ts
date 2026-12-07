export type BlockKind = "user" | "assistant" | "reasoning" | "tool";

export type ToolStatus = "running" | "ok" | "error";

export interface TextSegment {
  id: string;
  type: "user" | "assistant" | "reasoning";
  content?: string;
}

export interface ToolSegment {
  id: string;
  type: "tool";
  call_id?: string;
  tool?: string;
  summary?: string;
  arguments?: Record<string, unknown> | null;
  status?: ToolStatus;
  duration?: number | null;
  exit_code?: number | null;
  output?: string | null;
  error?: string | null;
}

export type Segment = TextSegment | ToolSegment;

export interface SessionSummary {
  id: string;
  title: string;
  created_at: number;
  updated_at: number;
  busy?: boolean;
  model?: string | null;
  harness?: string | null;
  harness_locked?: boolean;
  origin?: string | null;
  pinned?: boolean;
  target?: Record<string, unknown> | null;
  report_segment_id?: string | null;
}

export interface SessionDetail extends SessionSummary {
  segments?: Segment[];
}

export type TaskStatus = "backlog" | "todo" | "doing" | "review" | "done";

export type TaskPriority = "low" | "normal" | "high" | "urgent";

export interface BoardSessionSummary {
  id: string;
  title: string;
  busy: boolean;
  model: string | null;
  harness: string | null;
  harness_locked: boolean;
  updated_at: number;
}

export interface BoardTask {
  id: string;
  title: string;
  description: string;
  status: TaskStatus;
  priority: TaskPriority;
  tags: string[];
  position: number;
  model: string | null;
  harness: string | null;
  session_id: string | null;
  queued_at: number | null;
  run_id: string | null;
  started_at: number | null;
  finished_at: number | null;
  last_error: string | null;
  resume_pending: boolean;
  prompt_started: boolean;
  created_at: number;
  updated_at: number;
  comment_count: number;
  run_count: number;
  session?: BoardSessionSummary | null;
}

export interface TaskComment {
  id: string;
  body: string;
  created_at: number;
  run_id: string | null;
}

export type TaskRunStatus = "completed" | "error" | "cancelled";

export interface TaskRun {
  run_id: string;
  started_at: number | null;
  finished_at: number;
  status: TaskRunStatus;
  response: string;
  error: string | null;
}

export interface TaskDetail extends BoardTask {
  comments: TaskComment[];
  runs: TaskRun[];
}

export interface CommentResult {
  board: BoardSnapshot;
  detail: TaskDetail;
  deferred: boolean;
}

export interface BoardExecutorState {
  paused: boolean;
  running_task_id: string | null;
}

export interface BoardSnapshot {
  version: number;
  statuses: TaskStatus[];
  updated_at: number;
  tasks: BoardTask[];
  executor?: BoardExecutorState;
}

export interface TaskInput {
  title: string;
  description: string;
  status: TaskStatus;
  priority: TaskPriority;
  tags: string[];
    model: string;
  harness: string;
}

export interface DeleteTaskResult {
  board: BoardSnapshot;
  deleted_session: boolean;
}

export interface EnsureSessionResult {
  board: BoardSnapshot;
  session_id: string;
  created: boolean;
}

export interface ModelOption {
  id: string;
  label: string;
  model_id: string;
}

export interface HarnessOption {
  id: string;
  /** The harness yaml's one-gene mutation note, shown as the info tooltip. */
  mutation?: string | null;
  /** Falls back to the yaml reason when a base harness has no mutation. */
  reason?: string | null;
}

export interface RuntimeConfig {
  model?: string;
  harness?: string;
  models?: ModelOption[];
  default_model?: string;
  harnesses?: HarnessOption[];
  default_harness?: string;
  stream?: boolean;
  tools?: string[];
  error?: string | null;
}

/* ------------------------------------------------ workspace (/files) */

export type WorkspaceEntryType = "dir" | "file" | "symlink";

export interface WorkspaceEntry {
  name: string;
  path: string;
  type: WorkspaceEntryType;
  size: number | null;
  mtime: number;
  ignored: boolean;
  protected: boolean;
}

export interface WorkspaceTree {
  root: string;
  repo_root: string | null;
  is_git: boolean;
  path: string;
  entries: WorkspaceEntry[];
  hidden_ignored: number;
  truncated: boolean;
}

export interface WorkspaceFile {
  path: string;
  size: number;
  mtime: number;
  binary: boolean;
  truncated: boolean;
  lines: number | null;
  encoding: string | null;
  content: string | null;
}

export type ChangeStatus =
  | "modified"
  | "added"
  | "deleted"
  | "renamed"
  | "copied"
  | "typechange"
  | "untracked"
  | "conflicted";

export interface ChangeEntry {
  path: string;
  old_path: string | null;
  status: ChangeStatus;
  staged: boolean;
  unstaged: boolean;
  additions: number | null;
  deletions: number | null;
  binary: boolean;
  protected: boolean;
}

export interface ChangesCounts {
  total: number;
  modified: number;
  added: number;
  deleted: number;
  renamed: number;
  untracked: number;
  conflicted: number;
}

export interface WorkspaceRepo {
  path: string;
  name: string;
  branch: string | null;
  ahead: number;
  behind: number;
  counts: ChangesCounts;
  error: string | null;
}

export interface WorkspaceRepos {
  root: string;
  repos: WorkspaceRepo[];
  truncated: boolean;
}

export interface WorkspaceChanges {
  root: string;
  repo_root: string | null;
  is_git: boolean;
  git_error: string | null;
  branch: string | null;
  head: string | null;
  upstream: string | null;
  ahead: number;
  behind: number;
  entries: ChangeEntry[];
  counts: ChangesCounts;
  truncated: boolean;
}

export type DiffLineKind = "ctx" | "add" | "del" | "note";

export interface DiffLine {
  kind: DiffLineKind;
  old: number | null;
  new: number | null;
  text: string;
}

export interface DiffHunk {
  header: string;
  old_start: number;
  old_count: number;
  new_start: number;
  new_count: number;
  lines: DiffLine[];
}

export interface WorkspaceDiff {
  path: string;
  old_path: string | null;
  status: ChangeStatus;
  binary: boolean;
  truncated: boolean;
  hunks: DiffHunk[];
}

export interface DeltaFrame {
  type: "delta";
  id: string;
  channel: "assistant" | "reasoning";
  text?: string;
  seq?: number;
}

export interface ToolFrame {
  type: "tool.started" | "tool.completed" | "tool.failed";
  id: string;
  call_id?: string;
  tool?: string;
  summary?: string;
  arguments?: Record<string, unknown> | null;
  status?: ToolStatus;
  duration?: number | null;
  exit_code?: number | null;
  output?: string | null;
  error?: string | null;
  seq?: number;
}

export interface SegmentFrame {
  type: "segment";
  segment: Segment;
  seq?: number;
}

export interface RunStartedFrame {
  type: "run.started";
  run_id?: string;
  message?: string;
  seq?: number;
}

export interface RunCompletedFrame {
  type: "run.completed";
  answer?: string;
  iterations?: number;
  seq?: number;
}

export interface RunErrorFrame {
  type: "run.error";
  stage?: string;
  error?: string;
  seq?: number;
}

export type Frame =
  | DeltaFrame
  | ToolFrame
  | SegmentFrame
  | RunStartedFrame
  | RunCompletedFrame
  | RunErrorFrame;

/* -------------------------------------------- observation (/observation) */

export type ObsRange = "24h" | "7d" | "30d" | "90d" | "all";

/** ``null`` always means "no sample", never "0". */
export type Ratio = number | null;

export interface ObsTokens {
  prompt: number;
  completion: number;
  cached: number;
  summarizer: number;
  total: number;
}

export interface ObsLatency {
  llm: number;
  tool: number;
  summarizer: number;
  overhead: number;
}

export interface ObsStatusCounts {
  completed: number;
  error: number;
  cancelled: number;
}

export type ObsSort =
  | "updated_at"
  | "runs"
  | "tokens"
  | "tool_calls"
  | "tool_error_rate"
  | "duration_ms"
  | "summary_invalid";

export interface ObsSessionRow {
  session_id: string;
  /** ``null`` when the session file is gone but its runs remain. */
  title: string | null;
  origin: string;
  model: string;
  harness: string;
  models: string[];
  created_at: number;
  updated_at: number;
  first_run_at: number | null;
  last_run_at: number | null;
  runs: number;
  iterations: number;
  tool_calls: number;
  tool_errors: number;
  tool_error_rate: Ratio;
  tokens: ObsTokens;
  cache_hit_rate: Ratio;
  latency_ms: ObsLatency;
  duration_ms: number;
  ttft_ms: Ratio;
  compactions: number;
  summary_attempts: number;
  summary_invalid: number;
  status: ObsStatusCounts;
}

export interface ObsSessionPage {
  range: string;
  since: number | null;
  total: number;
  page: number;
  page_size: number;
  rows: ObsSessionRow[];
  generated_at: number;
}

export interface ObsToolRow {
  tool: string;
  calls: number;
  errors: number;
  error_rate: Ratio;
  total_ms: number;
  error_kinds: { kind: string; count: number }[];
}

export type ObsSpanKind = "llm" | "tool" | "summary";

export interface ObsSpan {
  kind: ObsSpanKind;
  label: string;
  start_ms: number;
  end_ms: number;
  status: string | null;
  iteration: number;
}

export interface ObsTimelineRun {
  run_id: string;
  start_ms: number;
  end_ms: number;
  spans: ObsSpan[];
}

export interface ObsTraceFacts {
  bytes: number;
  spans: number;
  truncated: boolean;
}

export interface ObsRunRow {
  run_id: string;
  run_index: number | null;
  status: string;
  has_answer: boolean;
  started_at: number;
  duration_ms: number;
  iterations: number;
  tool_calls: number;
  tool_errors: number;
  /** Requests that came back ``success`` (retries are not requests). */
  llm_requests: number;
  tokens: ObsTokens;
  latency_ms: ObsLatency;
  ttft_ms: Ratio;
  compactions: number;
  summary_attempts: number;
  summary_invalid: number;
  trace: ObsTraceFacts;
}

export type ObsSummaryKind = "compaction" | "yield" | "invalid" | "error";

export interface ObsSummaryEvent {
  run_id: string;
  iteration: number;
  kind: ObsSummaryKind;
  at_ms: number;
  strategy: string | null;
  duration_ms: Ratio;
  original_chars: number | null;
  request_chars: number | null;
  budget: number | null;
  reason: string | null;
  attempt: number | null;
  finish_reason: string | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
}

export interface ObsSummary {
  /** Session totals, from the run counters (always present). */
  compactions: number;
  attempts: number;
  invalid: number;
  summarizer_tokens: number;
  /** The tables below are the trace sample, not necessarily complete. */
  strategy_ms: number;
  strategies: { strategy: string; count: number }[];
  invalid_reasons: { reason: string; count: number }[];
  events: ObsSummaryEvent[];
  events_total: number;
  runs_without_trace: number;
  trace_truncated: boolean;
}

export interface ObsSessionDetail {
  session: ObsSessionRow;
  runs: ObsRunRow[];
  tools: ObsToolRow[];
  summary: ObsSummary;
  timeline: { truncated: boolean; runs: ObsTimelineRun[] };
  generated_at: number;
}
