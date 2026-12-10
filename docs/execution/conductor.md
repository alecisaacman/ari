# The Conductor

`ari coord` lets ARI hand coding work to Claude Code and Codex CLI, run them
side by side on separate branches, and keep the record in the Execution Fabric
ledger. The routing decision is in [ADR 0002](../adr/0002-provider-routing.md).

## Commands

| Command | What it does |
|---|---|
| `ari coord add "<task>" --paths a b` | Queue a task. Prefix `claude:` or `codex:` to pick the agent. The same task on the same paths is not added twice. |
| `ari coord tick` | Dispatch what can run now and wait for the agents. `--now` runs outside the overnight window; `--stub` uses stand-in agents. |
| `ari coord status` | Tasks, agents, caps and pause. |
| `ari coord review <task>` | Queue one review of a built branch by the other agent. |
| `ari coord done <task>` / `drop <task>` | Accept a branch (you merge it) or discard the task. Both free its paths. |
| `ari coord worker claude\|codex on\|off` | Take an agent out of rotation or bring it back. |
| `ari coord usage [--days N] [--runs]` | Tokens, time and limit hits per agent. |

## Lifecycle

`queued` → `running` → `built` (branch committed, waiting on you) → `done` or
`dropped`. A run that ends blocked or changes nothing goes to `needs_you`. A
review task goes `queued` → `running` → `done` and notes the verdict on the
built task.

- A review only ever goes to the agent that didn't build the branch, including on a
  retry: when that agent hits its plan limit, the review waits for it.
- A run that reports a result but then exits with an error or times out is `failed`,
  never `built`; any work it did is kept on the branch.
- A task left `running` by a crash or restart goes back to `queued` once its execution
  lease expires, with its work kept.
- The status file the desktop pet reads is written when agents start and as each one
  finishes, so it shows who is working while they work.

## Settings

| Variable | Default |
|---|---|
| `ARI_CONDUCTOR_REPO` | `~/Code/ari` |
| `ARI_CONDUCTOR_BASE` | `main` |
| `ARI_CONDUCTOR_CAPS_UNTIL` | `2026-12-21` (`never` turns caps off) |
| `ARI_CONDUCTOR_DAILY_CAP` | `3` real runs per agent per day |
| `ARI_CONDUCTOR_WINDOW` | `22:00-07:00` (`any` allows any hour) |
| `ARI_CONDUCTOR_WIP_LIMIT` | `2` open builds |
| `ARI_CONDUCTOR_LIMIT_HOURS` | `5` |
| `ARI_CONDUCTOR_RUN_TIMEOUT_SECONDS` | `7200` |
| `ARI_CONDUCTOR_WORKERS` | `real` (`stub` for stand-ins) |
| `ARI_CONDUCTOR_SCORE` | `on`: score each built branch ([scorekeeper](scorekeeper.md)) |
| `ARI_CONDUCTOR_SANDBOX` | `off`; `on` runs Claude with `config/sandbox/claude-worker.json` |
| `ARI_CLAUDE`, `ARI_CODEX` | `claude`, `codex` on `PATH` |

## Files

- Worktrees: `~/ARI/builds/<task>` on branch `coord/<id>`
- Usage log: `~/ARI/logs/conductor-usage.jsonl` (one line per run)
- Event log: `~/ARI/logs/conductor.jsonl`
- Pet status: `~/ARI/state/conductor-status.json`, read by the hummingbird

## Pause

`ari pause` now holds all execution: the conductor refuses to tick, stops running
agents (their tasks return to the queue with a checkpoint), session leases and
worker hand-offs are refused, the runtime worker backend does not start, and the
builder does not claim work. `ari resume` lifts it.

## Demo

`scripts/conductor-demo.sh` runs the whole flow with stand-in agents in a
throwaway home and clone: parallel builds, duplicate refusal, a review, a usage
limit handed over to the other agent, a refused tick while paused, and the usage
report.
