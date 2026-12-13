# ADR 0002: Routing Coding Work Between Claude Code and Codex

- Status: Proposed (proof of concept on branch `conductor-poc`)
- Date: 2026-12-07

## Context

Alec has two coding agents signed in on his Mac, both billed to plans rather than
API credits: Claude Code (Claude plan) and Codex CLI (ChatGPT Plus). Each has its
own usage limit. ARI should keep work moving overnight by deciding which agent
takes each task, without either agent's session becoming the record of the work.

## Decision

1. ARI is the conductor. Each job is an Execution Fabric task (ADR 0001); the
   agent run is an attempt with a lease. Conductor rows only add routing, claims,
   capacity and usage.
2. Agents run headless and are supervised by ARI: `claude -p --output-format json`
   and `codex exec --json`, each in its own git worktree on branch `coord/<id>`,
   with a strict JSON result schema. API-key variables are removed from their
   environment and `--bare` is refused, so a run can only use the plan login.
3. Routing is deterministic and recorded with every dispatch, first match wins:
   1. A task that names an agent (`claude: ...`, `codex: ...`) goes to it. A caller
      may instead ask for an agent first (the nightly loop asks for Claude Code): the
      task goes there when that agent can take work, and to the other by rule 2 when
      it can't.
   2. If only one agent can take work, it goes there (reviews excepted).
   3. A review goes to the agent that did not build the branch, or waits.
   4. Docs and writing go to Claude Code.
   5. Code changes go to Codex.
   6. Otherwise, the agent with fewer runs in the last five hours; ties go to Codex.
4. Two tasks may run at once only if their claimed paths do not overlap. At most
   two builds are open, and nothing new starts while a branch waits on Alec.
5. A usage-limit message marks that agent limited for five hours. The task is
   checkpointed and handed to the other agent from that checkpoint. One tick runs at a
   time, and a handoff interrupted by a restart is finished from the ledger, so a task
   is never dispatched twice.
6. `ari pause` is honored at dispatch and mid-run: running agents are stopped and
   their tasks go back to the queue with their work so far.
7. Real runs are capped (default 3 per agent per day, 22:00 to 07:00) through
   2026-12-21, configurable by environment.
8. ARI commits each agent's work locally. Nothing is pushed or merged by the
   conductor; Alec accepts (`ari coord done`) or drops each branch.

## Consequences

- Either agent can disappear mid-task without losing the work.
- Every run's tokens and duration are logged for cost review
  (`ari coord usage`). Claude's `total_cost_usd` is an API-rate equivalent, not a
  charge to the plan.
- Routing by keywords is coarse; the rule and reason are stored so they can be
  tuned from real runs.
