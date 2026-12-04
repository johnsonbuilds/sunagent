# Where the Project Writes to Disk

Everything the project persists is listed here.  The lists are grouped
by *what the files are for*, because that is the only question that
matters when you want to delete something, back it up, or commit it.

## The one runtime root

Everything the runtime writes at run time lives under a single root:

```
~/.sunagent/home/              ← AGENT_RUNTIME_HOME (default: ~/.sunagent/home)
├── sessions/                  one JSON document per browser conversation
│   └── sess-<hex12>.json
├── traces/                    one JSONL file per agent turn
│   └── run-<hex12>.jsonl
├── metrics/                   one JSONL index of run-level measurements
│   └── runs.jsonl
├── plugins/                   per-plugin data, one directory per plugin name
│   └── <plugin>/              e.g. an audit log the model must not write
├── board_events.jsonl         one JSONL line per board lifecycle change
└── memory/                    persistent cross-session memory (AGENT_RUNTIME_MEMORY=1)
    └── <whatever the agent organizes>
```

The root is resolved in one place — `src/agent_runtime/storage.py` —
so "where does this write?" always has the same answer.  Set
`AGENT_RUNTIME_HOME` to move the whole tree.

The default is a user directory, not the repository and not the venv: a
source checkout, a wheel install and a git-tag install all resolve
`~/.sunagent/home`, so a rebuild cannot delete run state and a read-only
install cannot raise.  `AGENT_RUNTIME_HOME` overrides it.

The file tools' root follows the same rule: `AGENT_RUNTIME_WORKSPACE` when
set, `~/.sunagent/workspace` otherwise — never the process cwd, so the
agent's sandbox does not depend on where the runtime was started.

`workspace/` is git-ignored: it is disposable run state.

> Compaction summaries are trace events (`context.llm_summary.yield`),
> not files under this runtime root. Persistent cross-session memory *is*
> under it (`<home>/memory/`), because it is durable state like sessions
> and traces: it must survive a change of sandbox, and a sandbox narrowed
> to `./workspace` must not hide it. The model is still shown a
> sandbox-relative path (`workspace/memory/…` with the default layout),
> since the file tools reject anything outside the sandbox.

| Artifact | Path | Written by |
|---|---|---|
| Browser conversations | `workspace/sessions/sess-*.json` | `webui/sessions.py` (`SessionStore.save`) |
| Run traces | `workspace/traces/run-*.jsonl` | `src/agent_runtime/trace.py` (`RunTrace._write_events`), via `webui/server.py` and `agent_runtime/cli.py` |
| Run metrics index | `workspace/metrics/runs.jsonl` | the run owner (`webui/server.py`, `agent_runtime/cli.py`, `integrations/harbor.py`) via `src/agent_runtime/metrics.py` (`afinalize_run` → `finalize_run` → `append_run_metrics`) |
| Plugin data | `workspace/plugins/<name>/**` | the plugin itself, through `storage.plugin_dir(name)` |
| Board lifecycle events | `workspace/board_events.jsonl` | `webui/board.py` (`_append_event`), from every board mutation |
| Persistent memory | `workspace/memory/**` | the agent itself, with the ordinary file tools (`src/agent_runtime/memory.py` renders the listing) |

An empty conversation is never written: the file appears with the
first message and disappears with the conversation.  A session that
never received a message exists only in memory.

`metrics/runs.jsonl` is derived: it can be rebuilt from the
`run.metrics` event each trace ends with (`scripts/rebuild_metrics.py`,
see `docs/observation.md` §2.2).  `board_events.jsonl` cannot be rebuilt —
`board.json` holds the authoritative current state, so the event stream is
history, not a source of truth.

## The agent sandbox

The agent's own working area is separate from the runtime state on
purpose: the model is told about these paths, so they are part of its
contract, not a side effect.  The root is `AGENT_RUNTIME_WORKSPACE`
(the working directory by default).

| Artifact | Path | Written by |
|---|---|---|
| Spilled tool observations | `<workspace>/.outputs/obs-<call_id>.txt` | `src/agent_runtime/agent/observations.py` (`OutputSpill.write`) |
| Generated scripts | `<workspace>/.scripts/<NNNN>.<ext>` | `src/agent_runtime/tools/code.py` |
| Anything the model writes | any workspace-relative path | `src/agent_runtime/tools/files.py`, `tools/patch.py` → `src/agent_runtime/execution/local.py` |

Both directories are git-ignored, and both are skipped by repo-wide
searches (`SKIP_DIRS` in `src/agent_runtime/execution/base.py`).

## Versioned research artefacts

These are meant to be committed — they are the record of what was
tried and what it scored.

| Artifact | Path | Written by |
|---|---|---|
| Harness manifests | `harnesses/<id>.yaml` | `src/agent_runtime/harness/` (`derive`), `src/agent_runtime/lineage.py` |
| Evaluation records | `evaluation/records/<id>.json` | `src/agent_runtime/evaluation.py` (`write_record`) |
| Analyses | `evaluation/analysis/*.md` | by hand |
| SWE-bench selections | `evaluation/swe_bench/{dev-50,smoke-10,eval-100}.json` | `evaluation/swe_bench/select_swe_tasks.py` |
| Generated Harbor task trees | `evaluation/swe_bench/dataset-*/<instance>/**` | `evaluation/swe_bench/build_swe_dataset.py` |

Evaluation records are immutable: `write_record` refuses to overwrite an
existing one.

## Outside the project

| Artifact | Path | Written by |
|---|---|---|
| Benchmark jobs and trials | `jobs/<job>/<trial>/**` | Harbor (external tool) |
| Per-trial agent trace | `jobs/<job>/<trial>/agent/agent-runtime.jsonl` | `src/agent_runtime/integrations/harbor.py` |
| Harbor task package cache | `~/.cache/harbor/tasks/packages/**` | Harbor (external tool) |
| Verifier output | `/logs/verifier/` inside the container | `evaluation/swe_bench/build_swe_dataset.py` |

## Environment variables that steer storage

| Variable | Default | Effect |
|---|---|---|
| `AGENT_RUNTIME_HOME` | `~/.sunagent/home` | the root of all runtime state (sessions, traces, memory) |
| `AGENT_RUNTIME_WEBUI_SESSIONS_DIR` | `<home>/sessions` | overrides just the conversation directory |
| `AGENT_RUNTIME_WORKSPACE` | the working directory | the agent's sandbox (`.outputs/`, `.scripts/`, model-written files) |
| `AGENT_RUNTIME_MEMORY` | off | set `1` to render the persistent-memory block |
| `AGENT_RUNTIME_MEMORY_DIR` | `<home>/memory` | overrides just the memory directory (must stay inside the sandbox to be reachable) |
| `AGENT_RUNTIME_SKILLS_DIR` | `skills/` | where `SKILL.md` bundles are *read* from |
| `AGENT_RUNTIME_SUMMARY_MODEL` | the agent's model | the model that writes the compaction summary |
| `--trace PATH` (CLI) | `<home>/traces/run-<hex12>.jsonl` | where a CLI run writes its trace |
