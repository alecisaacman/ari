# ARI

ARI is a local-first personal intelligence system. It runs on my own machine, keeps its
own memory, notices what needs attention, and acts only under explicit policy, with
approval before anything that changes the world outside its own records.

**ARI is the brain. ACE is how it shows up across surfaces.**

Current release: **v1.0** (see [docs/releases/v1.0.md](docs/releases/v1.0.md)).

## What ARI does today

- **Talks over iMessage.** I text my own thread; ARI hears it in seconds, thinks, and
  replies, and catches up in order after the Mac sleeps. No separate app, and no second
  brain on any surface.
- **Does plain requests without a model.** "What's on my list", "add this to GET DONE",
  "what's on my calendar tomorrow", "lock my Mac": ARI's own code does these exactly,
  instantly, and for free. Anything unclear goes to the model.
- **Remembers.** People, preferences, goals, and notes go into ARI's own store and are
  recalled before it answers. Memory lives in ARI, never in a model.
- **Keeps one list.** Tasks, commitments, and Apple Reminders (GET DONE) become open
  loops. Mentioning something again adds to the loop that's already open instead of
  filing it twice.
- **Reads my day.** Calendar, GET DONE, and Gmail (read only, when I ask).
- **Reminds and reviews.** Timed reminders with no model call; a morning review at 8:00
  and a night review at 21:00.
- **Notices on its own.** A deterministic signal engine checks for piling-up or stale
  loops, a drifting week, high stress, or a missed check-in, and texts only what's
  still true. A watchdog texts every failure once, never only a log.
- **Improves itself, with me in charge.** Each night ARI audits its own parts, reads its
  records, and proposes the one build that would help most. I approve it with "yes", a
  Claude session builds it on its own branch, ARI runs the tests, and nothing goes live
  until I say "ship it". See [docs/self-review.md](docs/self-review.md).
- **Documents its own build.** Every building day becomes "Day N of building ARI" in the
  content library: lessons, a short story, and video outlines from the day's commits.
- **Shows its insides.** The hub is a control panel into the same brain: Today (now
  and next), Content, and Inside ARI (open loops, reminders, alerts and why they fired, memory,
  conversations, builds, and spend). Desktop pets show ARI's state at a glance.

## How it thinks, and what that costs

One brain (`services/ari-core/src/ari_core/brain.py`) answers every surface. A small,
fast model handles routine messages and hands anything that needs research, drafting,
or judgment to a larger one. Every request is cached and costed, a monthly budget stops
model calls before it's exceeded, and the watchdog texts a day of unusual spend. The
nightly self-evaluation and builds run on my Claude plan, not API credits. A built-in
eval compares the routing against the larger model alone on realistic messages; see
[docs/imessage-surface.md](docs/imessage-surface.md) for the numbers.

## What's here

| Path | Role |
|---|---|
| `services/ari-core` | The brain and canonical runtime: conversation, memory, state, signals, reminders, reviews, builds, execution |
| `services/ari-api` | HTTP API over `ari-core`, including the control panel (`/brain/panel`) |
| `services/ari-hub` | The hub: a window into ARI, with a chat box to the same brain |
| `packages/ari-imessage-gateway` | iMessage surface (macOS): carries texts in and out |
| `packages/ari-memory` | ARI's local store (SQLite by default) |
| `packages/ari-telegram-gateway` | Telegram intake, an earlier surface kept for reference |
| `tools/ari-pet` | The desktop pets |
| `tools/ari-studio` | Narration, footage, captions, and the cut for build videos |
| `evals/brain` | Model-routing quality and cost eval |

## Design principles

- **One brain.** Every surface talks to the same conversation logic and records.
  Nothing lives only in a surface.
- **Records over recollection.** ARI's state is stored and read back, not remembered by
  a model.
- **Bounded execution.** ARI acts under policy: typed decisions, approvals decided in
  code from my own words, verified results, and a persisted trail for every step.
- **Durable continuity.** Execution tasks, attempts, ordered events, append-only
  checkpoints, and normalized results live independently of the worker that ran them.
- **Fix it where it lives.** When something is wrong, it's fixed in the component that
  owns the truth, not filtered downstream.
- **Local-first, not local-only.** My machine is the primary host today. Other surfaces
  extend the brain; they never replace it.

## Getting started

```bash
pip install -e .
ari --help
```

The iMessage surface needs macOS and a few one-time permissions; see
[docs/imessage-surface.md](docs/imessage-surface.md). Live ARI runs from tested
releases; see [docs/live-install.md](docs/live-install.md). Secrets and personal
identifiers live in a private env file outside the repository, never in it.

## Status and history

Where ARI stands now is in [docs/status/](docs/status/), and what's next in
[docs/roadmap.md](docs/roadmap.md). Progress notes are in
[docs/progress/](docs/progress/), and directions tried and set aside are in
[docs/paths-explored.md](docs/paths-explored.md).

## Security

See [SECURITY.md](SECURITY.md).
