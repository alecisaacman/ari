# ARI Phase Log

## v0.9-core-converged (April 2026)
- Canonical brain moved into `services/ari-core`
- API contract established in `services/ari-api`
- Hub converged into `services/ari-hub`
- Imports removed
- Hub-to-brain seam made API-first
- Execution layer added for bounded coding actions
- Operator lifecycle and verification became real

## v1.0 (December 2026): the supervised coding loop
v0.9 named the next milestone "v1.0-autonomous-coding-loop": generate coding actions,
execute, verify, retry, and stop on success or clean failure. What shipped does that
under supervision rather than alone:

- **Generate:** each night ARI audits its own parts and records and proposes the one
  build that would help most.
- **Approve:** I answer "yes", "hold" or "no"; ARI reads that from my words, never
  from a model.
- **Execute:** an approved build is built in a Claude session on its own branch and
  worktree, on my Claude plan.
- **Verify:** ARI runs the tests itself. New commits and passing tests make the build
  `built`; anything else makes it `stuck`, with the reason.
- **Retry:** a build that ran out of plan usage, or was left half-done, goes back on
  the list for the next night.
- **Ship:** nothing goes live until I say "ship it". ARI then retests, pushes to main,
  and installs the release.

Around the loop, ARI became a daily system: iMessage with catch-up after sleep,
plain requests without a model, GET DONE, Calendar, Gmail (read only), Mac control,
morning and night reviews, a watchdog, the content library and "Day N" stories, the
hub, and the desktop pets.

## Current state
ARI is now:
- live every day on my Mac
- improving itself under approval
- documenting its own build
- not yet autonomous: every build and every release needs my word

## Next milestone
Close the loop on what gets used, then coordinate Claude Code and Codex CLI as
workers under ARI. See `docs/roadmap.md`.
