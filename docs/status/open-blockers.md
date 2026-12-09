# Open Blockers

Updated for v1.0 (December 2026).

## Highest priority
1. ARI's API key. Anthropic has been refusing it (401). Reviews, replies that need a
   model, and the build stories stop until a working key is in `~/ARI/ari.env`. ARI
   texts this once a day in plain words. Plain requests, approvals, reminders, signals,
   and the nightly builds (on my Claude plan) keep working.
2. Proposals still depend on the nightly session running. It runs only while the
   Claude app is open.

## Waiting on setup only Alec can do
- A working API key in `~/ARI/ari.env`.
- The one-minute voice sample (`~/ARI/media/voice/record.sh`).
- Replicate for the studio (`ari-live connect-replicate`).

## Known limits
- The builder runs from a scheduled task in the Claude app, only while the app is
  open; the watchdog says when an approved build waited 30 hours.
- `ari pause` stops the execution engine, but not the nightly builder or a worker that's
  already running.
- A failure to send through Messages can't be texted; it stays in the log.
- The hub and iMessage keep separate threads over shared records.
