# Reviewing a video

`studio review <workdir>` serves one page on `127.0.0.1` with everything a finished video needs
from its owner. It is built so an agent's status message can be one line plus this command.

```sh
studio review <workdir>            # serve it and open the browser
studio review <workdir> --no-open
studio review <workdir> --summary  # print what needs you, and new requests, and exit
studio review <workdir> --picked-up <id>...       # an agent is on these comments
studio review <workdir> --done <id> --reply "..."  # done, with what changed
studio review --link                            # the page's link for the video worked on last (starts it if needed)
studio review --stop                            # stop review mode (every work folder, or name one)
studio export <workdir>            # gather the upload files; refuses while a privacy flag is open
```

With no work folder, `studio review` uses the one worked on last.

## One link

The page's token is kept in `review/token` (owner-only), so its link stays the same across
restarts. With `review_port = <port>` in the owner's studio config, the page for the video worked
on last gets that port, so the link can be bookmarked: a review server for another video that
holds it with no page open is stopped and the newer one takes it, while one whose page is open
keeps it (the newer page gets a free port). `review_idle_hours = 0` keeps the server running instead of
stopping after four hours with no page open. `studio review --link` prints the link, starting the
server in the background if it isn't running.

## Review mode (no commands)

Set `auto_review = true` in the owner's studio config (`~/.config/studio/config.toml`, or the file
`STUDIO_CONFIG` names; off by default). Then every `studio make` ends by opening review mode: it
starts `studio review` in the background, detached from the terminal, and opens the browser on the
page. There is one review server per work folder, recorded in `review/server.json` (pid, port and
token; owner-only permissions). Starting review mode again, or running `studio review` by hand,
reuses it: an open page notices a new render within a few seconds and offers it ("Load it at
m:ss"), never reloading by itself; until you press, it keeps streaming the version it loaded (the
server holds that file open, so a render swapping a new one in can't change what's playing). The
browser is opened again only if
no page is open. The server stops on `studio review --stop`, or by itself after
`STUDIO_REVIEW_IDLE_HOURS` (default 4) with no page open. A broken config file never fails a make:
review mode just stays off, with a note. `STUDIO_AUTO_REVIEW=0|1` overrides the setting.

## Privacy: flags, and who decides

The privacy scan finds the same thing many times (a URL is a new flag every time a page scrolls).
The page groups sightings into **decisions**: every flag with the same kind and masked text is one
group, and an agent can describe things the scan can't name (a chat sidebar, a memory answer) as
**agent flags** in `review/notes.json`, which may also `join` scan groups so one thing is one
decision (see `studio/privacy_groups.py` for the format). Each decision shows a frame of the
recording with the flagged box drawn on it, what it shows, why it's flagged, how often and how long
it's on screen in the cut, and a button per sighting that jumps the video there. Riskiest first:
secrets, card numbers, emails, phone numbers and the agent's own high-risk flags, then addresses,
ids and private URLs, then your private terms (one decision per term), then ordinary words that
sit near private things.

Two modes:

- **flag** (`privacy_mode = "flag"` in the owner's config, or `"mode": "flag"` in a plan's
  `privacy`): nothing is blurred until you choose **Blur it**. Blur boxes a plan asked for become
  flags too.
- **blur** (the default): red flags and agent flags are blurred and amber ones follow the plan's
  `pending`, until you choose otherwise.

Either way `studio export` refuses while any decision in the cut is open, and every individual
sighting is still listed under "Every sighting, and the original recording".

## The page

One dark editing bay, then a band per part:

- **The bay**: the rendered video large (captions, chapters, the current chapter's name on it), a
  **timeline** under it with a frame from every chapter and lanes marking the checks, privacy flags
  and clips (hover for the frame and time, click to jump), and **Needs you** beside it. The top bar
  counts what's left ("7 things left to decide"), with one segment per decision.
- **Needs you**: one card per open decision or check, coloured by kind, with a frame from that
  moment in the video (or the recording, for a check outside the cut). Click a card to jump the
  video there and box its span on the timeline; decide it and the next card is ready. Decided cards
  fold away with an Undo. Cards:
  - privacy decisions not made yet, riskiest first, each with "Blur it" or "Keep it visible";
  - checks a planner or agent asked for (`listen`, `check`, `privacy`): "Sounds right" or "Needs a
    fix" with an optional note, or for privacy, "Draw a blur box" (drag it over the recording; it
    is blurred for the check's whole span) or "Fine as is";
  - which edit to ship, when there is more than one candidate plan;
  - which thumbnail to use, when there is more than one.
- **Edits**: every candidate plan (`plan/<name>.json`; not `draft.json` or `*.prev.json`) side by
  side: length, parts, how it opens and ends, its clips, and the overlap that
  `studio plan --compare` computes. "Ship this edit" chooses the plan studio renders. If it isn't
  rendered yet, the page says so. Nothing renders from the page.
- **Clips**: each clip plays in a phone frame (9:16) or a wide one (16:9), with its post text;
  keep or drop it.
- **Thumbnails**: shown as they'd look in a feed, with the first title; click one to use it.
- **Upload kit**: a YouTube watch page built from the kit (the picked thumbnail, a title you can
  switch between the options, the description with chapters), then the chapters, tags and post
  drafts, each with a copy button.
- **Privacy flags**: every decision (above), then every sighting with the original recording.
- **Cut from the video**: the plan's editorial cuts with why, a frame and "Bring it back".
- **Comments**: every comment with its status and, once done, what changed.
- **Footer**: total time, each step's time and peak memory, and the output paths.

When decisions have changed since the last `studio make`, a banner says so.

### Frame stills

The frames on the cards, the timeline and the clip posters are cut with ffmpeg when the page is
served (and when `studio make` writes `review/index.html`) and cached in `review/stills/`. Each
file's name hashes the file it came from (path, size, modification time) and the moment, so a new
render gets new frames and stills nothing uses are removed. They never leave the machine.

## Comments: `review/requests.json`

Comment on anything: press **C** while the video or a clip plays (it pauses and opens a comment at
that moment), double-click the timeline, use **Comment** in the top bar, or the 💬 on a card, clip,
thumbnail, title, chapter, the description, a post or a privacy flag. Comments show on the
timeline, in the Comments band and on the thing they're about, with their status: **new** (waiting
for Claude), **picked up** (Claude is on it), **done** (with a line saying what changed). The page
polls for changes, so status moves without a reload, and a new render is offered, not forced. A comment
nobody picked up yet can be taken back. Each one saves to `review/requests.json`:

```json
{"version": 1, "requests": [
  {"id": "a1b2c3d4", "at": "2026-01-01T12:00:00+0000", "text": "say it more slowly",
   "item": "clip:c1-hook", "label": "Clip c1-hook (9:16) at 0:04", "video_t": 863.1, "clip_t": 4.2,
   "status": "done", "reply": "Slowed the line to 0.9x", "picked_at": "...", "done_at": "..."}
]}
```

`studio review <workdir> --summary` (and the end of `studio make`) lists the new ones for the
agent; `--picked-up <id>...` marks them picked up (`all` for every new one) and `--done <id>
--reply "..."` finishes one with what changed.

### Comments reach an agent by themselves

With `review_on_comment = ["<command>", ...]` in the owner's studio config, the review server runs
that command once new comments are saved and the owner has stopped typing for a moment
(`STUDIO_COMMENT_DEBOUNCE_S`, default 45 s), with `STUDIO_WORKDIR`, `STUDIO_REQUEST_IDS` and
`STUDIO_REQUEST_COUNT` in its environment and nothing else from the page. What it does is the
owner's choice (for example, start an agent session in their own app that runs `--summary`,
`--picked-up` and `--done`). Each comment is handed over once; if the command fails, they're handed
back and tried again with the next comment or server start, and one still not picked up 15
minutes after it was handed over is handed over again then too. Its output goes to `review/hook.log`
(owner-only). studio itself contacts nothing.

## Decisions: `review/decisions.json`

One file holds every choice (all keys optional; a work folder without it reads as "nothing
decided"):

```json
{
  "version": 1,
  "edit": "auto",
  "thumbnail": {"file": "thumb02.jpg", "text": "Short line"},
  "clips": {"teaser": "drop"},
  "checks": {"c1a2b3c4d5e": "ok"},
  "notes": {"c1a2b3c4d5e": "say the number more slowly"},
  "blurs": [{"check": "c9f8e7d6c5b", "t0": 300, "t1": 318, "x": 0, "y": 60, "w": 600, "h": 640}],
  "privacy": {"<flag id>": "blur"}
}
```

`studio make` applies it:

- `edit` picks `plan/<edit>.json` as the plan every step reads. The owner's settings in
  `plan/edit.json` (output, captions, privacy, ...) carry over where the picked plan has none, and
  manual blurs are always the union of both, so picking an edit never unblurs anything.
- dropped clips aren't cut; their files move to `clips/dropped/` and come back without
  re-encoding if the clip is kept again. Unchanged clips are reused.
- the picked thumbnail is copied to `kit/thumbnail.jpg` and named in the upload kit. A pick lapses
  if a later plan no longer makes that picture.
- `blurs` join the plan's manual blurs (so the video re-renders).
- `privacy` is mirrored to `privacy/decisions.json`, the file the render has always read. Choices
  made in the old privacy report still count.

`studio plan <workdir> --check` reports how the decisions apply to the plan it installs (clips
that stay dropped, a pick of another edit, privacy choices that carry over).

## Checks from agents: `review/notes.json`

A planner puts checks in its plan (`"checks"`, see [plan-format.md](plan-format.md)). Any agent
can add more after the fact without touching the plan:

```json
{"checks": [
  {"kind": "listen", "source_in": 640, "source_out": 652, "by": "agent",
   "note": "Is the number in this sentence right?"},
  {"kind": "privacy", "source_in": 300, "source_out": 318, "by": "agent",
   "note": "An account page is open in a browser tab and not blurred."}
]}
```

Times are source seconds (into the recording), so they survive re-cuts. A check's id is derived
from its content unless it gives one.

## Safety

The server listens on 127.0.0.1 only. Every request needs the random token in the printed URL
(then a SameSite=Strict, HttpOnly cookie), a Host header naming this server, and for a POST, no
foreign Origin. The page is built on each load with a fresh script nonce and a Content Security
Policy that allows nothing from outside the server; everything is inline, and all text from plans
and agents is inserted as text, never as HTML. Files are served only from fixed folders of the work
folder. `review/server.json` holds the token, so it is written owner-only. Review mode's
`/api/shutdown` (what `--stop` calls) needs the same token, Host and Origin checks as every other
POST.

## As a plain file

`studio make` and `studio review` also write the page to `review/index.html`. Opened as a file it
plays the video and clips and shows everything, read-only, and says to run `studio review` to
decide.

## Decisions render by themselves

Decisions saved on the page (a privacy choice, a clip kept or dropped, a thumbnail) render without
anyone running `studio make`: once the video is out of date with them and you've stopped deciding
for about 20 seconds, the review server starts `studio make` in the background (output in
`review/make.log`, owner-only). Nothing on the page moves while it runs; a banner says it's
rendering, and when it lands the page offers the new version instead of reloading. Decisions
saved during a render start one more when it ends. One make runs per work folder at a time,
whoever started it (the page, an agent or a terminal): a second waits for the first.
`STUDIO_NO_AUTO_MAKE=1` turns this off, and the banner goes back to showing the command.

## Projects, history and the live view

One recording is one project, and one project is one work folder holding every video made from it:
the long cut (`out/video.mp4`, id `main`) and each clip (`clips/<name>-16x9.mp4` and `-9x16.mp4`,
id `clip-<name>`).

- `history/versions.json` lists every version of every video: its number, when it was made, the
  make that made it, why (`studio make --reason`, or "your decisions on the review page" for a
  render the page started), which steps re-ran, its length and size. A version is added only when
  the file really changed, so a make that reuses a clip adds nothing.
- `history/<video>/v<n>.mp4` (and `v<n>-9x16.mp4` for a clip's vertical cut) is the kept file, and
  `v<n>.jpg` a small poster frame. The newest `history_keep` (default 5) keep their files; older
  ones stay listed without them. The long cut's versions are hard links where the file system
  allows (the render renames a new file over the old one, so the link holds the old version);
  clips are copied, because they're rewritten in place.
- `history/live.json` is the make running now: its steps in order, the one running and since when,
  the steps already visited and which of them re-ran, and how long each took last time (from
  `metrics/`). `history/events.jsonl` has a line per make start, step done, and make done, failed or
  stopped. A make whose process is gone reads as stopped.

On the review page, **Project** shows each video as a card: its live state (making, with the
step; queued; or idle), its versions as buttons (press one to play that version in place), and
when and why each was made. It polls `/api/project` every few seconds while a make runs and never
replaces a video that's playing. **All projects, live** opens `/projects`: every work folder in
the studio folder, the ones being made first, each with its videos, and a button that opens that
project's own review page (starting its server in the background if it isn't running). Both
need the page's token like everything else; `/projects` only reads files under the studio folder,
and only poster frames recorded in a project's `history/versions.json`. The listing carries no
other project's link or token: another project's page (with its own token) is handed out only when
you press its button, which starts that project's server if needed. A project made before history
existed shows its versions once its own review server has run: it records what it holds then as
each video's v1.
