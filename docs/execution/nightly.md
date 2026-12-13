# The nightly self-improvement loop

One run a night, at 11 PM, on Alec's plans. It never calls the Anthropic API.
`ari-live setup` installs the launchd job (`com.<user>.ari.nightly`); it does nothing
until `ari-live connect-builds` turns the builder on.

## What a night does

`python -m ari_core.nightly run` takes exactly one step:

| State of the build list | Step |
|---|---|
| ARI is paused | Nothing. |
| A build is approved | **Build.** Claude Code builds it in its own worktree (headless, sandboxed by `config/sandbox/claude-worker.json`), ARI runs the tests itself, Codex reviews the branch read-only, and the scorekeeper scores it against main. |
| A proposal or a built branch waits on Alec | Nothing new: one thing at a time. |
| Nothing approved, nothing waiting | **Evaluate.** Claude Code reads `self_evaluation.evidence` and the code, read-only, and proposes the one build that would help most (`config/schemas/build_proposal.json`). |

The agent edits; ARI commits its work (the agent has no git writes) and checks the
branch itself: new commits and passing tests, or `stuck` with the reason. A run that
failed is `stuck` even if what it left passes, with its work kept on the branch. Until
the review and the score are in, the build stays `building`: nothing can ship it and
the poller doesn't announce it. A build a dead run left `building` for 3 hours goes back
to approved at the start of the next night.

After a build:

- scored **worse** than main: dropped (`declined`, with the reasons in its result). Alec never sees it as built.
- touches ARI's guardrails (`guarded_changes` in the conductor: the grader, pause, approvals, decisions, spend, how tests run, or lines taken out of existing tests): built, marked "Not scored", his to judge.
- otherwise: built, with Codex's verdict and the score in its result.

The iMessage poller texts each new proposal and each built or stuck build once, as
before. "Ship it" ships a built branch the same way it always has.

## Limits and costs

- Each agent runs at most `ARI_LOOP_RUNS_PER_AGENT` (3) times a night; a night starts
  at noon, so a retry after midnight counts against the same night. A normal night is
  one or two runs: build plus review, or one evaluation.
- Both agents use their plan logins. `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
  `OPENAI_API_KEY` and `CODEX_API_KEY` are removed from the loop's own process and from
  every agent it starts; `--bare` (which bills the API) is refused.
- A plan limit puts the build back for the next night. Codex at its limit leaves the
  branch built, marked "Codex review: not run".

## When it goes wrong

Every night writes `~/ARI/state/loop/last-night.json` (`python -m ari_core.nightly
status` prints it). The watchdog texts Alec when the last night failed, when the
loop hasn't run for 26 hours (the Mac was off at 11 PM and hasn't woken since), or when
it was turned on more than 26 hours ago and has never run (the job isn't loaded, or it
dies before writing anything). `nightly.py` and `config/schemas/` are guardrails: a
branch that changes them is never scored, only judged by Alec.

## What isn't in it yet

- Codex never builds: when Claude Code is at its limit, the build waits a night
  instead of moving to Codex. The conductor already does that handoff; moving builds
  onto it is the next step.
- The local model's part (summaries and the night's own record for the
  self-documentation machine) has started: each night's record goes into ARI's own
  record of its day, which the local model writes, and the nights that worked on a
  build show on the hub's Growth page ([self-review.md](../self-review.md#build-days)).
  Summaries of the build itself still arrive with the model seam.
