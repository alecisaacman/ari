# Roadmap

Updated for v1.0 (December 2026).

## Where ARI is

v1.0 is a supervised self-improvement loop on top of a working personal system: ARI
runs live on iMessage, keeps my lists and memory, reviews my day, notices what needs
attention, and each night proposes the one build that would help most. I approve, a
Claude session builds, ARI tests, and nothing goes live until I say "ship it".

## Current focus: the hub

The hub is where ARI is seen and steered. It matters more than any new surface.

- Make Today (now and next) the first place I look each morning.
- Show every build, from proposal to shipped, with what it changed and whether it got
  used.
- Keep the Content page as the one place the build story is made.

## Next

### 1. Close the self-improvement loop (built)

Seven days after a release, the nightly self-evaluation reads the build log and tool use
and says whether what shipped got used, blocked on a setup step, failing, or unmeasured
(see [self-review.md](self-review.md)). A proposal like an unused build carries that
record against it; one like a used build carries it in its favor. Still to do: an
approved build like a used one goes ahead of the others in the nightly queue (today the
oldest approved builds first).

### 2. Agent coordination: the hummingbird as conductor

ARI routes coding work between Claude Code and Codex CLI, each on its own plan, so the
two never build the same thing twice. ARI holds the claims, the caps, and the approvals;
the agents only build. Pause stops every running worker. A proof of concept exists and
is being tried before it lands here.

Later: a shared space where Claude's retriever, the ChatGPT pet, and ARI's hummingbird
are seen working together.

### 3. Content from the build

- Done: ARI demos its own features. Each new or changed feature runs for real once,
  recorded and checked, on the hub's Growth page; only a failure texts me
  ([self-review.md](self-review.md#demos-ari-shows-what-it-can-do)). Next: a demo for
  each new build the nightly loop ships.
- The first produced video (Day 23), in my voice.
- Posting with approval: LinkedIn, then Instagram. ARI never posts on its own.
- A floating-head narrator, once the base video is right.

### 4. Lower running cost

- Done: texting ARI runs on my Claude plan, with a small local model as the offline
  backup and the writer of ARI's own daily record ([local-model.md](local-model.md)).
- Next: the nightly review, build story, script review and company research move off
  the API key onto the plan.
- Later: fine-tune the local model on ARI's own graded data; a local model for the whole
  brain needs a bigger Mac.
- Local narration instead of Replicate, where the Mac can hold it.

### 5. Capture from anywhere

- Phone-side offline capture to GET DONE.

## Parked

- **A live screensaver.** `/ambient/status` already gives ARI's state with no model
  call, so the screensaver itself would cost nothing to run. It's parked because the
  hub comes first.
- **Career Command and Telegram.** Kept in the repository for reference, not being
  developed.

## Non-goals right now

- Unsupervised autonomy: ARI proposes and builds, but I approve every build and every
  release.
- Agents acting outside ARI's records without my approval.
- Cloud hosting or multi-user deployment.
- Consumer-polished UI.

The focus is a durable, explainable core that gets better every week and shows how.
