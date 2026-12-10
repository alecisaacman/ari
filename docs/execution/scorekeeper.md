# The Scorekeeper

ARI judges each change to itself against the version before it. A change that scores
worse never reaches Alec.

## Two free lanes

| Lane | What it runs | Worse when |
|---|---|---|
| Tests | The whole suite, in a throwaway worktree of each version | A test that passed now fails, a test that passed is gone (deleted, renamed or skipped), fewer tests pass, or the run fails outside any test (a session hook such as the protected-state guard): that version can't be scored |
| Replay | Alec's real past requests plus `evals/replay/scenarios.json`, sent through each version's own conversation code with a recorder in place of the model | A scenario the old version met is missed, or a request that worked now crashes |

A real request has no fixed right answer, so when a change answers one differently it
is listed for Alec ("3 of your past requests now answered differently"), not counted
against the change: the difference may be the point.

Neither lane calls a model or reaches the network. A third lane, the model replay
(`evals/brain/run_eval.py`, on API credits), stays manual.

## The replay set is private

`python -m ari_core.modules.scorekeeper harvest` reads the conversation ARI keeps per
channel and appends new requests to `~/ARI/state/scorekeeper/cases.jsonl` (mode 600).
A request counts as accepted unless Alec's next message corrects it ("no", "wrong",
"that's not what I asked"). If the correction arrives after the request was harvested, the stored
case is updated. This repository is public: only the synthetic scenarios
live here.

## Commands

```
python -m ari_core.modules.scorekeeper harvest
python -m ari_core.modules.scorekeeper score main my-branch [--no-tests]
```

`score` prints the verdict (better, same, worse) with reasons and exits 1 when worse.

## In the conductor

Every branch an agent builds is scored against `ARI_CONDUCTOR_BASE` before Alec sees it
(`ARI_CONDUCTOR_SCORE=off` turns this off). Worse is dropped with its reasons. A branch
that changes the grader or ARI's guardrails (the scorekeeper, `evals/`, the sandbox,
the conductor, pause, approvals, the builder, how Alec's words become decisions
(`conversation.py`, `action_desk.py`, `builds.py`), worker leases, the spend budget,
migrations, dependencies, or any `conftest.py`,
`pytest.ini`, `tox.ini` or `setup.cfg`, which change how the tests run, or any line taken out of an
existing test file; adding tests is scored as usual) is not scored:
a change can't be judged by the scorekeeper it rewrites, so it goes to Alec.
