# Where the Project Writes to Disk

Everything the project persists is listed here.  The lists are grouped
by *what the files are for*, because that is the only question that
matters when you want to delete something, back it up, or commit it.

## The one runtime root

One configuration item, `SUNAGENT_ROOT` (default `~/.sunagent`), holds
everything the runtime owns, split by access rule:

```
$SUNAGENT_ROOT/                     ← SUNAGENT_ROOT (default: ~/.sunagent)
├── workspace/                      ← the agent sandbox: the only writable root
│   ├── memory/                     persistent cross-session memory (on by default; AGENT_RUNTIME_MEMORY=0 disables)
│   │   └── <whatever the agent organizes>
│   ├── .outputs/                   spilled tool observations
│   └── .scripts/                   generated scripts
└── state/                          ← the run ledger: readable, never writable
    ├── sessions/                   one JSON document per browser conversation
    │   └── sess-<hex12>.json
    ├── traces/                     one JSONL file per agent turn
    │   └── run-<hex12>.jsonl
    ├── metrics/                    one JSONL index of run-level measurements
    │   └── runs.jsonl
    ├── plugins/                    per-plugin data, one directory per plugin name
    │   └── <plugin>/               e.g. an audit log the model must not write
    ├── board.json                  the web UI task board
    └── board_events.jsonl          one JSONL line per board lifecycle change
```

The root is resolved in one place — `src/agent_runtime/storage.py` —
so "where does this write?" always has the same answer.  Set
`SUNAGENT_ROOT` to move the whole tree; `state/` and `workspace/` never
move apart.

`state/` sits outside the sandbox on purpose: writes are locked to
`workspace/`, so the model can read its own ledger but cannot rewrite it.
That is what makes traces, `metrics/runs.jsonl` and plugin audit logs
evidence.  `plugins/` keeps its own level inside `state/` so a plugin
name can never collide with `sessions/`, `traces/` or `metrics/`.

The default is a user directory, not the repository and not the venv: a
source checkout, a wheel install and a git-tag install all resolve
`~/.sunagent`, so a rebuild cannot delete run state and a read-only
install cannot raise.

> Compaction summaries are trace events (`context.llm_summary.yield`),
> not files under this root.  Persistent cross-session memory *is* under
> it, inside the sandbox (`workspace/memory/`): the file tools' write lock
> is the sandbox, so a memory the model could not write would be useless.
> The listing is spelled sandbox-relative (`memory/…`), which is exactly
> how the model must address it.

| Artifact | Path | Written by |
|---|---|---|
| Browser conversations | `state/sessions/sess-*.json` | `webui/sessions.py` (`SessionStore.save`) |
| Run traces | `state/traces/run-*.jsonl` | `src/agent_runtime/trace.py` (`RunTrace._write_events`), via `webui/server.py` and `agent_runtime/cli.py` |
| Run metrics index | `state/metrics/runs.jsonl` | the run owner (`webui/server.py`, `agent_runtime/cli.py`, `integrations/harbor.py`) via `src/agent_runtime/metrics.py` (`afinalize_run` → `finalize_run` → `append_run_metrics`) |
| Plugin data | `state/plugins/<name>/**` | the plugin itself, through `storage.plugin_dir(name)` |
| Board | `state/board.json` | `webui/board.py` (`BoardStore.save`) |
| Board lifecycle events | `state/board_events.jsonl` | `webui/board.py` (`_append_event`), from every board mutation |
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

The sandbox is `workspace/` under the same root.  The model is told about
these paths, so they are part of its contract, not a side effect.

| Artifact | Path | Written by |
|---|---|---|
| Spilled tool observations | `workspace/.outputs/obs-<call_id>.txt` | `src/agent_runtime/agent/observations.py` (`OutputSpill.write`) |
| Generated scripts | `workspace/.scripts/<NNNN>.<ext>` | `src/agent_runtime/tools/code.py` |
| Persistent memory | `workspace/memory/**` | the agent, via `tools/files.py` |
| Anything the model writes | any workspace-relative path | `src/agent_runtime/tools/files.py`, `tools/patch.py` → `src/agent_runtime/execution/local.py` |

Both hidden directories are git-ignored, and both are skipped by repo-wide
searches (`SKIP_DIRS` in `src/agent_runtime/execution/base.py`).

Reads are open by default (plugin assets live in `site-packages`, never
inside the sandbox); writes are locked to `workspace/`.  See
`docs/plugin-architecture.md` §8.6.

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

`SUNAGENT_ROOT` is the only knob that moves the tree.  `AGENT_RUNTIME_HOME`,
`AGENT_RUNTIME_WORKSPACE` and `AGENT_RUNTIME_MEMORY_DIR` were removed in
3.6.0 without transitional aliases: setting them does nothing.  To migrate
an existing install, move `<old home>/sessions|traces|metrics|board*|plugins`
to `$SUNAGENT_ROOT/state/` and `<old home>/memory` to
`$SUNAGENT_ROOT/workspace/memory` (see
`docs/sunagent-root-layout-change.md` §8).

| Variable | Default | Effect |
|---|---|---|
| `SUNAGENT_ROOT` | `~/.sunagent` | the runtime root: `workspace/` + `state/` |
| `AGENT_RUNTIME_WEBUI_SESSIONS_DIR` | `<root>/state/sessions` | overrides just the conversation directory |
| `AGENT_RUNTIME_MEMORY` | on | set `0` to skip the persistent-memory block (`<root>/workspace/memory`) |
| `AGENT_RUNTIME_ALLOW_EXTERNAL_READS` | on | set `0` to confine reads to the sandbox as well |
| `AGENT_RUNTIME_SKILLS_DIR` | `skills/` | where `SKILL.md` bundles are *read* from |
| `AGENT_RUNTIME_SUMMARY_MODEL` | the agent's model | the model that writes the compaction summary |
| `--trace PATH` (CLI) | `<root>/state/traces/run-<hex12>.jsonl` | where a CLI run writes its trace |
