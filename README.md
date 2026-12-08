# SunAgent

> A small, readable Agent Runtime built from first principles.

SunAgent is a modular, provider-agnostic runtime for tool-calling agents. The engine (loop, tracing, events, executors) stays stable; everything that shapes an agent's behavior — prompt, tools, limits, context, recovery, skills — is versioned data in a YAML **harness manifest**. Change one gene, rerun a benchmark, and attribute the score change to that mutation.

- Any OpenAI-compatible Chat Completions endpoint, with streaming and reasoning replay
- Harness genome with lineage, content hashes, and immutable evaluation records
- Schema-validated tool calls; malformed model output never enters history
- Context strategies (`full_history`, `compact_observations`, `llm_summary`) with output spilling
- Per-category LLM retries, tool-error feedback, and a context-window hard gate
- Two event streams: internal `RunTrace` JSONL and user-facing `EventEmitter`
- Run-level metrics index plus a session-level observation page (tools, timing, tokens, cache, compaction)
- CLI and browser UI over the same runtime; Harbor adapters for benchmarks

## Architecture

```text
CLI · Web UI · Harbor adapter
        │  AgentEvent / frames
Channels (CLIRenderer · WebUIChannel)
        │  run_turn(...)
AgentTurn (loop · context · recovery)
        │
HarnessSpec · LLM provider · Tool registry · Execution
        │
RunTrace JSONL · state/metrics/runs.jsonl · workspace/
```

`RunTrace` is the compact internal stream for debugging and benchmark analysis. `EventEmitter` is the channel-facing stream that carries live text, tool cards, and thinking blocks. Channels know nothing about the loop; the loop knows nothing about HTTP or terminals.

## Quick Start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env
```

Configure an OpenAI-compatible provider in `.env`:

```dotenv
LLM_API_KEY=your-api-key
LLM_BASE_URL=https://api.example.com/v1
MODEL_ID=your-model
```

Run one prompt, or omit it for interactive mode:

```bash
uv run agent "List the files in the current directory"
uv run agent --harness coding-v2 "Fix the failing test"
uv run agent --trace ~/.sunagent/state/traces/demo.jsonl "Inspect the repo"
```

`agent` is the installed console script (`agent_runtime.cli`);
`uv run python run_agent.py` still works from a checkout as a shim.
Without `--harness`, the runtime uses `AGENT_RUNTIME_HARNESS`, then `general-v1`.

### File tool boundary

`read_file` / `list_dir` / `grep_search` / `find_files` may read outside the
workspace root by default, because plugin assets (skills, `references/`) are
installed in `site-packages`. Writes never leave the root: `write_file`,
`edit_file` and `apply_patch` reject an outside path with
`path escapes the workspace`. This is a usability trade-off, not a security
boundary — for a read-only or exposed deployment set
`AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0` to restore strict isolation.

### Web UI

```bash
# one-time / after front-end changes
cd webui/frontend && npm install && npm run build && cd ../..

# start the FastAPI host
uv run webui --port 8000
```

Open <http://127.0.0.1:8000>. The UI is a Next.js app (`webui/frontend/`)
exported to static files and served by FastAPI. `./run.sh start` builds
the front end automatically when its sources changed, then starts the
server. Sessions and traces live under `~/.sunagent/state/`. The UI can run shell
commands, so set credentials before exposing it:

```dotenv
AGENT_RUNTIME_WEBUI_AUTH_USER=admin
AGENT_RUNTIME_WEBUI_AUTH_PASSWORD=<long random string>
```

Basic auth is not encryption — keep it on localhost, use an SSH tunnel, or terminate TLS in a reverse proxy. `run.sh` wraps local development (`start`, `status`, `logs`, `restart`, `stop`).

## Project Layout

| Path | Contents |
|---|---|
| `src/agent_runtime/agent/` | Turn orchestration, tool loop, context, observations |
| `src/agent_runtime/tools/` | Shell, file, search, patch, code, and symbol tools |
| `src/agent_runtime/harness/` | Genome schema, YAML loader, lineage CLI |
| `src/agent_runtime/execution/` | Local/Harbor executors, workspaces, command guard |
| `src/agent_runtime/` | Events, tracing, run metrics/config, memory, skills, storage, channels |
| `webui/` | FastAPI server, session store, static-export hosting |
| `webui/frontend/` | Next.js front end (title bar, sidebar, transcript, composer) |
| `harnesses/` | Versioned agent manifests |
| `evaluation/` | Benchmark tasks, immutable records, analyses |
| `scripts/` | Harbor runner with Docker image GC |
| `docs/` | Subsystem design and usage guides |

## Harnesses

Six behavior genes define a run: `prompt`, `tools`, `control`, `context`, `recovery`, and `skills`. Manifests also reserve a no-op `verification: {enabled: false}` block for a future gate; it is parsed and versioned but ignored at runtime. Lineage lives beside them as `id`, `parent`, `mutation`, and `reason`. `genes_hash` covers genes only, so editing `reason` changes nothing behaviorally. Every trace starts with a harness header, keeping each run attributable.

```bash
uv run python -m agent_runtime.harness tree      # family tree + warnings
uv run python -m agent_runtime.harness derive    # create a child
uv run python -m agent_runtime.harness record    # archive a benchmark run
uv run python -m agent_runtime.harness annotate  # tag a failure mode
uv run python -m agent_runtime.harness report    # scores and deltas
```

Example derivation:

```bash
uv run python -m agent_runtime.harness derive general-v4 \
  --from general-v3 \
  --mutation "raise max_iterations for long tasks" \
  --reason "smoke runs hit the iteration cap" \
  --set control.max_iterations=160
```

Never edit an existing harness in place; derive a child so changes stay attributable. See [`docs/harness-manifest-and-lineage.md`](docs/harness-manifest-and-lineage.md).

## Tools

`tools.enabled` selects what the model sees; `read_output` is always available.

| Tool | Purpose |
|---|---|
| `run_command` | One shell command; non-zero exits are normal results |
| `read_file` / `write_file` | Paged reading; full-file creation or rewrite |
| `edit_file` / `apply_patch` | One unique match, or atomic multi-block edits |
| `list_dir` / `read_output` | List directories; page spilled observations |
| `grep_search` / `find_files` | Regex content search; wildcard discovery |
| `find_symbol` / `find_references` | Tree-sitter Python symbol lookup and usages |
| `execute_code` | Run a complete Python, Bash, R, or Node script |

Scripts are saved under `.scripts/`; long observations spill to `.outputs/`.

## Context, Memory, Skills

Context strategies are `full_history`, `compact_observations` (deterministic folding over budget), `llm_summary` (structured LLM snapshot plus a verbatim recent tail), and `turn_fold` (fold completed tool rounds in place). A `memory/` listing is injected into the system prompt by default (set `AGENT_RUNTIME_MEMORY=0` to disable); the agent maintains it with file tools. The directory lives inside the agent sandbox (`<SUNAGENT_ROOT>/workspace/memory`), which is the only root the write lock allows, so the prompt spells every path relative to the sandbox and the model can keep writing there. A harness declaring `skills: [name]` loads `skills/<name>/SKILL.md` (relative to the process working directory by default; `AGENT_RUNTIME_SKILLS_DIR` overrides the directory). Each skill needs front-matter `name` and `version`, and its core body is capped at 4000 characters: put longer material in `skills/<name>/references/` and point to it from `SKILL.md`. The injected block declares playbook boundaries, versions, directories and precedence. No skills ship with the repo today.

## Where it writes

One knob, `SUNAGENT_ROOT` (default `~/.sunagent`), holds everything the runtime owns:

```text
$SUNAGENT_ROOT/
├── workspace/    the agent sandbox: the only writable root (memory, .outputs/, .scripts/)
└── state/        the run ledger: sessions, traces, metrics, board, plugins
```

The model can read `state/` but never write it, so traces and audit logs stay evidence. See [`docs/storage.md`](docs/storage.md) for the full layout.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `LLM_API_KEY` / `LLM_BASE_URL` / `MODEL_ID` | — | provider connection |
| `AGENT_RUNTIME_MODEL_CATALOG` | `./model.json` | per-model endpoints for the Web UI picker |
| `AGENT_RUNTIME_HARNESS` | `general-v1` | default harness |
| `SUNAGENT_ROOT` | `~/.sunagent` | the runtime root: `workspace/` (agent sandbox) + `state/` (sessions, traces, metrics, board) |
| `AGENT_RUNTIME_STREAM` | `1` | set `0` to disable streaming |
| `AGENT_RUNTIME_COMMAND_GUARD` | `blocklist` | `off`, `blocklist`, or `allowlist` |
| `AGENT_RUNTIME_MEMORY` | on | set `0` to disable persistent memory (`workspace/memory/`) |
| `AGENT_RUNTIME_WEBUI_HOST` / `PORT` | `127.0.0.1` / `8000` | Web UI bind address |

See [`.env.example`](.env.example) for all knobs. Keep real keys out of Git.

## Evaluation

Every finished run writes two machine-written records: `run.config` (the
conditions) and `run.metrics` (the measurements, appended to
`state/metrics/runs.jsonl`). Everything below reads from those plus the
board event stream and `evaluation/records/` — nothing re-parses traces on
demand.

### The observation page

`/observation` in the Web UI answers two questions per conversation: what it
did (tools called, how often, how long, how many failed, what the context
layer did) and what it cost (tokens, cache hits).

| Endpoint | Source |
|---|---|
| `GET /api/observation/sessions` | `metrics/runs.jsonl`, grouped by `session_id` |
| `GET /api/observation/sessions/{id}` | that session's traces (tool table, timeline, compaction events) |

Filters are `range` (`24h` / `7d` / `30d` / `90d` / `all`), `origin`,
`harness`, `model` and a free-text search; harness and model options come from
the data, so they only list values that occur. The table sorts by last
activity, runs, tool calls, failure rate, tokens or invalid summaries.

Selecting a session opens a detail panel: totals (tokens, cache hit, TTFT,
trace size), a stacked bar of where the wall time went (LLM / tools /
compaction / overhead), one timeline row per run with a bar per LLM request,
tool call and compaction, the tool table (calls, failures, failure rate, total
time, error kinds) and the compaction/summary event table (attempts, duration,
characters in → out, invalid reasons). A rate with an empty denominator
renders `—`, never `0%`.

### Benchmarks

```bash
uv sync --group eval

uv run harbor run \
  -d terminal-bench/terminal-bench-2 \
  --agent agent_runtime.integrations.harbor:HarborAgent \
  -l 1 --debug
```

For longer runs, use the image-GC wrapper:

```bash
uv run python scripts/run_with_image_gc.py \
  --dataset terminal-bench/terminal-bench-2-1 \
  --harness terminal-v1 --job-name tb2-1-terminal-v1 -n 4 --timeout-multiplier 3
```

Then archive and compare:

```bash
uv run python -m agent_runtime.harness record jobs/<job-name> \
  --model your-model --notes "what changed"
uv run python -m agent_runtime.harness report
```

Details: [`docs/observation.md`](docs/observation.md),
[`evaluation/terminal_bench/readme.md`](evaluation/terminal_bench/readme.md), and
[`evaluation/swe_bench/readme.md`](evaluation/swe_bench/readme.md).

## Observability and Tests

Two recording layers per run:

- **`RunTrace`** (`state/traces/<run_id>.jsonl`) — the harness header on
  line 1, a `run.config` record at run start, then spans (`agent`, `llm`,
  `tool`) and policy events (context, retries, budgets, guards, skills), and a
  final `run.metrics` record. Each record carries `run_id`, `event_id`,
  `event_type`, `timestamp`, `iteration`, and `data`; tool arguments and
  results are intentionally not stored.
- **Run metrics index** (`state/metrics/runs.jsonl`) — one compact line per
  run: outcome, iterations, tool calls and error kinds, token usage, latency
  breakdown, TTFT, retries, compactions, policy blocks, edited files, error
  stage/code. It carries the join keys (`origin`, `run_id`, `session_id`,
  `task_id`, `run_index`, `harness_id`, `genes_hash`, `model`), so views slice
  by origin, harness, model, or day without touching traces. Readers tolerate
  unknown and missing fields, writes never fail a run, and
  `uv run python scripts/rebuild_metrics.py --write` regenerates the index from
  the traces (dry run without the flag) — deleting `metrics/` loses no
  information.

```python
from agent_runtime.agent import RunTrace, run_turn

trace = RunTrace(run_id="run-001", output_path="state/traces/run-001.jsonl")
answer = await run_turn("What's the weather in Singapore?", llm, tools, trace=trace)
```

```bash
uv run pytest -q
uv run pytest tests/agent -q       # one area while iterating
uv run pytest tests/webui -q       # observation store, API, and index budgets
```

## Docs

[`harness-manifest-and-lineage.md`](docs/harness-manifest-and-lineage.md) · [`user-facing-events-and-cli-renderer.md`](docs/user-facing-events-and-cli-renderer.md) · [`webui.md`](docs/webui.md) · [`observation.md`](docs/observation.md) · [`storage.md`](docs/storage.md) · [`agent-runtime-architecture-review.md`](docs/agent-runtime-architecture-review.md)

## Contributing

This repository is maintained by humans and AI coding agents. Coding rules and principles live in [`AGENTS.md`](AGENTS.md).

## License

Apache 2.0
