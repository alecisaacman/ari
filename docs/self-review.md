# Morning and Night Reviews, and ARI's Build List

Twice a day ARI looks at where I am and where it falls short.

- **Morning (8:00):** the day's calendar, what matters today on GET DONE and in my open
  loops, and what to start with.
- **Night (21:00):** what I checked off and what moved, what's still open, and how
  tomorrow starts.

Reviews, the build story and script review run on my Claude plan by default, with no API
key (see [local-model.md](local-model.md)); if the plan can't answer, the review is skipped
and the watchdog tells me why. The rest of this paragraph applies to `ARI_BRAIN_PROVIDER=api`.
When Anthropic refuses a review because the API credits are used up, ARI texts me once
that day, since reviews, stories, and replies that need a model stop until I top them
up (the nightly self-evaluation and builds run on my Claude plan and keep going), and
the desktop pets show it. A review missed while the Mac slept still goes out when ARI next runs, until noon for
the morning and midnight for the night. "ARI review" asks for one any time. The times
come from `ARI_REVIEW_MORNING` and `ARI_REVIEW_NIGHT` in `~/ARI/ari.env` (`off` turns
one off). Each review is kept as an ARI note.

## How a review is written

ARI gathers facts deterministically from its own records and Apple's: open loops,
state, reminders, GET DONE, the calendar, what was checked off, today's conversation,
its build list, and what shipped in the last day (the build log). Only the writing calls
a model (about 2 cents a review), and the model may use only those facts.

## The build list, and the nightly self-evaluation

Proposals come from a nightly self-evaluation, not from the reviews. The reviews are
short, about my day, and written through the API; asked to propose a build too, they
almost always proposed nothing, so in a month the list got one entry.

The nightly self-improvement loop (below) evaluates ARI, on my Claude plan rather than
API credits, on any night with nothing approved and nothing waiting on me. `python -m ari_core.self_evaluation
evidence` prints what ARI knows about itself:

- **Health**: an audit of every part (poller, both reviews, API credits and spend,
  the live release, the builder, the watchdog) from the markers each part leaves. A
  part that went quiet fails the audit even when nothing logged an error, which is how
  the reviews stopped for four days unnoticed.
- **Self-knowledge**: `~/ARI/state/self-knowledge.md`, ARI's running account of itself
  (what each part does, how well it works, what was tried and learned), which each
  session reads and rewrites. It is local, not in this public repo.
- Two weeks of records: tool use and errors, what I said to ARI, what shipped and
  whether it got used (judged a week after each release; see below), what the watchdog
  has open, and API spend by channel.

The session reads the code it needs to judge, then runs `propose` with the one build
that would help me most. Only one proposal waits at a time.
"yes", "hold", "no" and "ship it" on a waiting build are read from my own words, not by
the model, so a dead API key or an empty budget can't strand a build. (Until December
2026 only the model read them: when Anthropic refused the key, my "yes" was lost, the
proposal sat unanswered, and the nightly evaluation stopped proposing.) A bare word
decides a build only when ARI's last text was about one (it named the build, or it was
the dead-key or no-credits notice) or ARI hasn't said anything yet; after anything
else, "yes" goes to the brain as an answer to that. "Ship it" and a numbered word
("hold 2") always mean a build. Every word numbers the same list (everything waiting on
me, oldest first, each marked proposed, held or built), and a number is read against the
list ARI last showed me, so "ship it 2" is always the 2 I saw; a number that no longer
matches, or points at a build the word can't apply to, is refused rather than moved.
Holding a finished build keeps it built, so "ship it" still works later, and a held
proposal still takes "yes" or "no". From the
terminal, `python -m ari_core.self_evaluation decide approve|hold|decline` answers the
waiting proposal.

When Anthropic rejects ARI's API key, ARI texts me one plain line that day instead of
the raw error with every review, and the audit's "API key" part fails.
ARI texts it to me once, after quiet hours: "yes" approves it and the next session
builds it; "hold" leaves it. The morning and night reviews never talk about builds;
build texts come only from the build system. When I ask ARI for something it can't do, it still offers to add it
to the list (`build_proposals`, which the hub shows).

## Approved builds build themselves

With the builder on (`ari-live connect-builds`), launchd runs the nightly
self-improvement loop at 11 PM (`python -m ari_core.nightly run`; see
[execution/nightly.md](execution/nightly.md)). It never touches the API: Claude Code
and Codex run on my plans, with API keys stripped from their environment.

When a build is approved, the loop claims it (a fresh worktree on branch
`ari/build-<id>` from GitHub's main under `~/ARI/builds`), has Claude Code build it
headless and sandboxed, and runs the tests itself: new commits and passing tests make
the build `built`; anything else makes it `stuck`, with the reason. Codex then reviews
the branch read-only, and the scorekeeper scores it against main. A build that scores
worse is dropped and never reaches me; one that touches ARI's guardrails waits for me
unscored; otherwise the review and the score go in its result. A plan limit puts the
build back for the next night. A build left half-done for 3 hours goes back on the list.

The old way still works for a build I want to watch: a Claude session runs
`python -m ari_core.builder claim`, builds, and runs `finish`.

ARI texts me each result once. Nothing goes live until I say "ship it": ARI then brings
the branch up to date with main, tests it again, pushes it to main, and installs it as
the live release. launchd runs a night the Mac slept through when it wakes; a night
that failed or didn't run reaches me by text through the watchdog.

## The build log

Every release `ari-live install` puts live is recorded in ARI's build log (`build_log`):
the commits it shipped since the release before, in their own words, and the files
they touched. Reviews read it beside tool use, so ARI can judge what was worth building
and what to build next, and "what did we build this week?" answers from it. It is also
the raw material for telling the story of building ARI.

## A week after: did it get used?

Seven days after a release goes live, ARI judges it by its first week
(`ari_core.release_review`). When `ari-live install` logs a release, it also records the
tools the release added or changed: tool names quoted on a changed line of its code
(tests and docs don't count). A release logged before that is read from its commits'
own words. A week later each release is one of:

- **used**: one of its tools answered at least once that week, counted per tool;
- **unused**: its tools were there all week and nobody called them;
- **blocked**: its commits name a setup step that still isn't done (an `ari-live
  connect-…` step, read from the variable that step leaves in `~/ARI/ari.env`, or the
  voice sample file). Blocked is never counted as unused;
- **failing**: its tools were called, and every call errored;
- **unmeasured**: it changed no tool ARI logs (the loop, the watchdog, the hub), so tool
  use can't say. Unmeasured weighs neither way.

The nightly self-evaluation's evidence lists these first, under
`did_what_shipped_get_used`, for releases one to four weeks old. When the session
proposes a build that resembles a judged release (it names one of that release's tools,
or shares enough of its words), the closest release's record goes into the proposal's
reason, so I see it when ARI texts me: "Weighing against it: a similar build, …, shipped
Dec 7 and nobody called calendar_delete in its first week", or "In its favor: … was used
in its first week: mac_open 12x". A release that shipped a build from the list is named
by that build (the "ship it" result names its commit). Nothing here calls a model.

## The build story (the content engine)

The series is "Day N of building ARI": Day 1 is the first day ARI's repository has
commits (April 10, 2026), and each later day with commits is the next day. At 9:30 PM on
a day with work, or when I text "ARI story", ARI turns that day's commits into a story
(`ari_core.build_story`): one to three lessons about what was worth building and what
broke; the day in 80 to 160 words; and one or two short-form video outlines (hook, beats,
caption). The lessons come first because ARI's next reviews read them, so the story feeds
its self-improvement before it feeds any post. ARI texts me the story; it never posts
anything.

Every day lives in ARI's content library (`ari_content_items`,
`modules/self_documentation/library.py`), the one place content is kept. Each item goes
through the content process in order: idea (ARI wrote it, or I rewrote it), script
(approved), production (recording, voice, editing), ready (the finished short-form or
long-form piece exists), posted; or it's skipped. Nothing reaches ready without
production and nothing is posted that wasn't ready; an item steps back one stage at a
time. A day ARI writes starts as an idea, because hooks come from commits, which say
what ARI could do, not what I did. The hub shows the library on its own page, /content;
texting "what's in production" or "approve day 19's script" works through ARI's tools.
The older self-documentation idea bank reads the library too.

On the Content page I can rewrite any day's script (hook, beats, caption) and ask ARI
to review it (`ari_core.script_review`). ARI checks it two ways: rules without a model
(a hook of 16 words or fewer, three to six beats, about 20 to 75 seconds spoken, a
caption that opens "Day N of building ARI") and an editor's read by the deeper model
against that day's commits (every claim true to what was built, a hook that earns
attention without overstating, a flow from problem to build to what changed, plain
words). It passes the script or returns notes. "Approve script" only works on a
version that passed; editing an approved script sends it back to idea for a new
review, and scripts are locked once production starts. Rewriting a day keeps its
stage. `python -m ari_core.build_story import-notes` moved the days first written as
ARI notes into the library. `python -m ari_core.build_story backfill --repo
PATH` writes every day so far. Only the writing calls a model, and only with the commits'
own words.

## Production: ARI's studio

Starting production on a day ("Start production" on the Content page, or telling ARI)
has ARI's studio (`tools/ari-studio/studio.py`, through `ari_core.content_production`)
make the video in the background:

1. **Narration** in my voice: Chatterbox, an open-source voice-cloning model, speaks
   each line of the approved script (the hook, each beat, a sign-off) from my one-minute
   sample at `~/ARI/media/voice/alec-sample.wav` (recorded once with
   `~/ARI/media/voice/record.sh`). Without the sample it uses the model's default voice.
   This Mac (an M1 with 8 GB) can't hold the model, so it runs on Replicate's GPUs, paid
   per second with no subscription (`ari-live connect-replicate`). Every second is
   counted at Replicate's dearest GPU rate against a monthly cap,
   `ARI_STUDIO_MONTHLY_USD` ($5); past it the studio stops. `ARI_STUDIO_VOICE=local`
   runs it on this machine instead, for a bigger Mac. Locally I chose to leave
   Chatterbox's inaudible AI watermark off (`ARI_STUDIO_WATERMARK=1` turns it on);
   Replicate's hosted copy always adds it. Posts get the platform's own AI-generated
   label either way.
2. **Footage** chosen per beat: the diff of the day's commit that shares the most
   words with the beat, with the matching lines lit; a big-number card for a beat
   with a number; a re-created ARI message (labelled as one) for a beat about
   texting; a lesson card; otherwise the beat's own words, never unrelated code.
   The hook gets a title card and the sign-off ARI's hummingbird. Nothing personal goes
   in (no texts, calendar, or to-dos), because the video is public.
3. **Captions** a few words at a time, timed across each spoken line.
4. **The cut**: ffmpeg pushes slowly into each shot, lays the captions over it, and
   joins it all with the narration into a 1080 x 1920 MP4 in `~/ARI/media/out`.

Cards and captions are drawn by headless Chrome, because this Mac's ffmpeg has no text
drawing. The model and its dependencies live in their own environment
(`~/ARI/media/venv`), never in ARI's runtime. When the video is done the studio
attaches it to the day (`ari api content video`), and it plays on the Content page. A
day can't be marked ready to post until it has a video; that step stays mine. A
floating-head narrator (an open-source lip-sync model) is the next layer, once the base
video is right.


## Demos: ARI shows what it can do

Self-documentation is ARI reviewing itself while it is built and used, and showing it.
A daily record says what happened; a demo proves it. Each feature worth showing has a
demo in `modules/self_documentation/demo_catalog.py`: a short script that runs the
real feature, records what ARI showed, and checks each step held up
(`modules/self_documentation/demos.py`).

The first demo is "ARI answers when Claude is down". It sends one message three times:
with the plan up, with the plan off so the local model answers (and says it's the
backup), and with both off so ARI says plainly it couldn't answer. The staged outages
are muted, so they don't reach the daily record or the watchdog, and no tool in a demo
can act on anything.

After 10:30 PM the iMessage poll runs every demo that hasn't run at its current version,
once a night. A demo runs again when its version goes up, which is how a changed
feature gets shown again. Each run keeps a JSON record and an asciicast recording in
`~/ARI/demos/<demo id>/`; the local model writes a one-line caption from the real
output, and when it is off ARI's code writes a plain one. Only a failed demo texts me,
through the watchdog. The hub shows every run on its own page, /growth (creator only):
held up or failed, each step, the caption, and a replay of the recording at its real
timing. `python -m ari_core.modules.self_documentation.demos run <id>` runs one now;
`list` shows the catalog and `due` what would run tonight. `ari api growth --json`
gives the page's data.
