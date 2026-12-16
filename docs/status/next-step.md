# Next Step

Updated for v1.0 (December 2026). Build sessions read this file, so it says what is
true now.

## Where ARI is
ARI runs live on iMessage (replies in seconds, catch-up after sleep), with GET DONE,
Calendar, Gmail (read only), Mac control, the hub (Today, Content, Inside ARI), and
the desktop pets. Plain everyday requests run without a model. It reviews my day at
8:00 and 21:00. Each night the "ARI builds" session audits every part of ARI,
proposes the one build that would help most, builds what I approved on its own
branch, and runs the tests; it ships only on "ship it". A "yes", "hold", "no" or
"ship it" on a waiting build is read from my words, not by the model, so a dead API
key can't strand a proposal. Every building day becomes a story in the content
library. The watchdog texts every failure once.

## Immediate next implementation
Agent coordination: ARI routes builds between Claude Code and Codex CLI, under caps and
a pause that stops every worker.

The self-improvement loop is closed: seven days after a release, the nightly
self-evaluation says whether what shipped got used (or was blocked on a setup step,
failing, or unmeasured), and a proposal like an unused build carries that record
against it. Left over: putting an approved build like a used one first in the queue.

## Then, in priority order
1. The first produced video (Day 23): needs the voice sample and Replicate connected.
2. Posting with approval: LinkedIn, then Instagram.
3. A floating-head narrator.
4. A local model for ARI's brain, on a bigger Mac.
5. Phone-side offline capture to GET DONE.
