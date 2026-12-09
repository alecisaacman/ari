# Desktop Pets

Each service has a pet that lives on top of the desktop, apart from its app: ARI's
hummingbird and Claude's golden retriever. They are small Mac apps built from one program
(`tools/ari-pet`), one app bundle per character, floating above other windows on every
desktop, with no Dock icon. Clicking a pet opens its app: the hummingbird opens the hub, the
retriever opens Claude.

- **It hovers.** The hummingbird floats up and down off the ground and drifts a little,
  and only settles on a perch when it's asleep or out of credits.
- **Drag it anywhere.** It swings into a drag, half as far as the retriever does. It
  remembers where you leave it.
- **Click it** to open the hub. **Hover** for a one-line status. **Right-click** to open
  the hub, ask what's going on, hide it for an hour, or quit.
- **Its moods show ARI's state:** idle (breathing, blinking), thinking while ARI handles
  a message, perked up with a red dot when something needs me, asleep when ARI is
  paused or late at night, gray and droopy with an empty battery when the budget or
  Anthropic credits run out, and dozing gray when ARI hasn't checked in for a few
  minutes.
- **New messages from ARI** appear in a bubble above it, even with the hub closed.

The pet never calls a model or the API. ARI's iMessage poller writes
`~/ARI/state/pet-status.json` on every poll (`ari_core/pet_status.py`), and the pet
reads it every two seconds. `ari-live install` rebuilds the pet into
`~/Applications/ARI Pet.app` when its source changes; `ari-live setup` starts it at
login. `ARI Pet --snapshot DIR` draws every pose to PNGs for checking the art.

## ARI's hummingbird

The hummingbird is eight generated photos, cut out at full resolution with the same
import step as the retriever's (below). It replaced the drawn owl ARI first had.

## Claude's retriever

Claude's pet reads Claude's own local session files (`~/.claude/projects`), not ARI's
records. It works (tongue out, wagging, thinking dots) while Claude is mid-task,
perks up with a red dot when Claude has finished and is waiting, says Claude's last
reply in a bubble, lies down with sad eyes when Claude hits a usage limit, and
sleeps when the Claude app is closed or it's late. It is `~/Applications/Claude
Pet.app`, started at login the same way.

### Photo poses

Claude's retriever is meant to be photorealistic. The eight poses are generated as
photos (prompts in `tools/ari-pet/art/claude/PROMPTS.md`), then
`tools/ari-pet/import-art.sh` lifts each dog out of its background with Apple's Vision
subject lifting and files it in `tools/ari-pet/art/claude/`. `ari-live install`
bundles them into Claude Pet. The pet shows the photo for the moment (sitting, panting
while Claude works, alert when Claude waits, asleep, sad at a usage limit, lifted,
leaping, startled), mirrored to face the way it's dragged, with breathing, bounce, and
sway on top. Until the photos exist, it draws the dog instead.

### Codex pets from photos

`tools/ari-pet/codex-sheet.swift` turns one cut-out photo per animation into a Codex
pet sprite sheet: Codex's 8 x 9 grid of 192 x 208 cells (idle, running right and left,
waving, jumping, failed, waiting, busy, review), with breathing, a trotting bob, a jump
arc, or a tilt across each row's frames. The result goes in
`~/.codex/pets/<name>/` with a `pet.json`, and Codex lists it as a pet.
