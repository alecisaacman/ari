# The nightly self-improvement loop

One run a night, at 11 PM, on Alec's plans. It never calls the Anthropic API.
`ari-live setup` installs the launchd job (`com.<user>.ari.nightly`); it does nothing
until `ari-live connect-builds` turns the builder on.

## What a night does

`python -m ari_core.nightly run` takes exactly one step:

| State of the build list | Step |
|---|---|
| ARI is paused | Nothing. |
| A build is approved, or the conductor still holds one | **Build.** The build goes to the [conductor](conductor.md) as one task. Claude Code is asked first and builds it in the build's own worktree (headless, sandboxed by `config/sandbox/claude-worker.json`); when it can't take work, Codex builds instead (see below). ARI runs the tests itself, the agent that didn't build the branch reviews it read-only, and the scorekeeper scores it against main. |
| A proposal or a built branch waits on Alec | Nothing new: one thing at a time. |
| Nothing approved, nothing waiting | **Evaluate.** Claude Code reads `self_evaluation.evidence` and the code, read-only, and proposes the one build that would help most (`config/schemas/build_proposal.json`). |

The agent edits; ARI commits its work (the agent has no git writes) and checks the
branch itself: new commits and passing tests, or `stuck` with the reason. A run that
failed is `stuck` even if what it left passes, with its work kept on the branch. Until
the review and the score are in, the build stays `building`: nothing can ship it and
the poller doesn't announce it. A build a dead run left `building` for 3 hours goes back
to approved at the start of the next night, unless the conductor still holds its task.

## Handing a build between the agents

A plan limit on one agent doesn't cost the night. The loop claims the approved build
(its branch `ari/build-<id>` and worktree, as before) and enters it with the conductor
under the key `build:<id>`, asking for Claude Code first. From there the conductor's
rules apply:

- Claude Code at its plan limit, or out of tonight's runs: Codex builds, in the same
  worktree, from the work so far (`codex exec --sandbox workspace-write`, no network).
  Codex limited partway: the build goes back to Claude Code the same way.
- The review goes to the agent that didn't finish the build, never the one that did.
  When that agent can't take work tonight, the build is held one night, still
  `building` and unannounced, and reviewed the next night. If the reviewer still can't
  then, the build goes to Alec marked "review: not run".
- Both agents limited: the build goes back to approved with its work kept, and the next
  night continues the same task.
- The build's result says who built it and who reviewed it.

No build runs twice. The build's id is its key, so entering it again returns the task
that is already open. While a run is out, its lease holds the task; one tick runs at a
time; and a night that finds a task the conductor still holds (a restart, a crash
mid-handoff, a review that waited) continues that task in its worktree instead of
claiming the build again. When the build list has the result, the loop closes the
conductor's task; from there "ship it" decides the branch.

What still holds whichever agent builds: ARI runs the tests itself, a branch that
scores worse is dropped, and a branch that touches the guardrails is never scored.

After a build:

- scored **worse** than main: dropped (`declined`, with the reasons in its result). Alec never sees it as built.
- touches ARI's guardrails (`guarded_changes` in the conductor: the grader, pause, approvals, decisions, spend, how tests run, or lines taken out of existing tests): built, marked "Not scored", his to judge.
- otherwise: built, with who built it, the reviewer's verdict and the score in its result.

The iMessage poller texts each new proposal and each built or stuck build once, as
before. "Ship it" ships a built branch the same way it always has.

## Limits and costs

- Each agent runs at most `ARI_LOOP_RUNS_PER_AGENT` (3) times a night; a night starts
  at noon, so a retry after midnight counts against the same night. A normal night is
  one or two runs: build plus review, or one evaluation. A run that ends at a plan
  limit counts. Builds and reviews also count against the conductor's own daily cap
  while it is in force; its overnight window doesn't apply, since the loop has its hour.
- Both agents use their plan logins. `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
  `OPENAI_API_KEY` and `CODEX_API_KEY` are removed from the loop's own process and from
  every agent it starts; `--bare` (which bills the API) is refused.
- A plan limit on one agent moves the build to the other; on both, it puts the build
  back for the next night with its work kept (see above).

## When it goes wrong

Every night writes `~/ARI/state/loop/last-night.json` (`python -m ari_core.nightly
status` prints it). The watchdog texts Alec when the last night failed, when the
loop hasn't run for 26 hours (the Mac was off at 11 PM and hasn't woken since), or when
it was turned on more than 26 hours ago and has never run (the job isn't loaded, or it
dies before writing anything). `nightly.py` and `config/schemas/` are guardrails: a
branch that changes them is never scored, only judged by Alec.

## What isn't in it yet

- The evaluation still runs on Claude Code only: with Claude Code at its limit there
  is no proposal that night.
- A build whose reviewer is limited waits for the next night's run, not for the hour
  the limit lifts: the loop runs once a night.
- The local model's part (summaries and the night's own record for the
  self-documentation machine) arrives with the model seam.
