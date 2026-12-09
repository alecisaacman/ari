# Oct 29 to Nov 12: ARI builds itself, under approval

The last progress note was Oct 28 (iMessage brain and hub). These two weeks turned
the build list into a loop that runs every night, gave ARI a way to tell its own
story, and made its failures and costs visible. The Nov 6 brain trace is a separate
note.

## The build loop
- **Approved builds build themselves** (Oct 28 to 29). A build log records every
  release. An approved build is built in a Claude session I can watch, on its own
  branch and worktree; ARI runs the tests and texts the result. Nothing goes live
  until "ship it".
- **On my plan, not API credits** (Nov 6). The builder's session had been inheriting
  the API key and billing the API. It now gets the environment without it.
- **ARI evaluates itself and proposes** (Nov 12). The reviews proposed one build in a
  month. Now the nightly session audits every part of ARI from the markers each part
  leaves, reads two weeks of its records, rewrites its self-knowledge file, and
  proposes the one build that would help most. One proposal waits at a time.

## Seeing what breaks and what it costs
- **The watchdog** (Nov 10) texts every failure once, and again when it works,
  instead of writing over one log line.
- **No spend ARI doesn't know about** (Nov 10). Every model call is costed, the
  monthly limit is texted when it stops ARI, and a day over $0.25 or spend from an
  unknown channel is texted with the breakdown (Nov 12).
- **Plain requests without a model** (Nov 10). List, GET DONE, calendar, and Mac
  commands run in ARI's own code, instantly and for free.

## Telling the story
- **"Day N of building ARI"** (Oct 29). Each building day's commits become lessons,
  a short story, and video outlines. Day 1 is April 10, 2026.
- **One content library** (Nov 3) with its own hub page and a real process: idea,
  script, production, ready, posted. I write the scripts; ARI reviews them against
  the commits (Nov 5).
- **The studio** (Nov 5) narrates on Replicate under a $5 monthly cap, picks footage
  per beat, captions, and cuts a vertical video. The first video waits on my voice
  sample.

## Smaller
- iMessage hears a text in seconds and catches up after sleep (Oct 29).
- `/ambient/status` gives a screensaver ARI's state with no model call (Nov 6).
- Tests refuse to touch live ARI state (Nov 6).

## What didn't work
- The reviews stopped for four days before anyone noticed. That is why the audit
  judges each part by the markers it leaves, not by errors logged.
- Hourly build sessions spent plan usage finding nothing approved. They now run
  nightly at 10:45 PM.
