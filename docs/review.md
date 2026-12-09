# Reviewing a video

`studio review <workdir>` serves one page on `127.0.0.1` with everything a finished video needs
from its owner. It is built so an agent's status message can be one line plus this command.

```sh
studio review ~/Movies/studio/<name>          # serve it and open the browser
studio review ~/Movies/studio/<name> --no-open
studio review ~/Movies/studio/<name> --summary  # print what needs you and exit
```

## The page

- **Needs you**: the open decisions and checks, with how many are left. Each item has a play
  button for its exact moment and the buttons that decide it; decided items fold away with an
  Undo. Items:
  - privacy flags not reviewed yet (amber flags in the cut), one item with "Blur all" or one by one;
  - checks a planner or agent asked for (`listen`, `check`, `privacy`): "Sounds right" or "Needs a
    fix" with an optional note, or for privacy, "Draw a blur box" (drag it over the recording; it
    is blurred for the check's whole span) or "Fine as is";
  - which edit to ship, when there is more than one candidate plan;
  - which thumbnail to use, when there is more than one.
- **Video**: the rendered output with captions and chapters, and a strip under it marking the
  checks (top lane) and the privacy flags (bottom lane). Click anywhere on it to jump.
- **Edits**: every candidate plan (`plan/<name>.json`; not `draft.json` or `*.prev.json`) side by
  side: length, parts, how it opens and ends, its clips, and the overlap that
  `studio plan --compare` computes. "Pick this edit" chooses the plan studio renders. If it isn't
  rendered yet, the page says so and shows the `studio make` command. Nothing renders from the page.
- **Clips**: each clip plays in 16:9 and 9:16, with its hook and post text; keep or drop it.
- **Thumbnails**: pick one.
- **Upload kit**: titles, description with chapters, chapters, tags and post drafts, each with a
  copy button.
- **Privacy**: the privacy report, with the original recording.
- **Footer**: total time, each step's time and peak memory, and the output paths.

When decisions have changed since the last `studio make`, a banner says so with the command.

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
folder.

## As a plain file

`studio make` and `studio review` also write the page to `review/index.html`. Opened as a file it
plays the video and clips and shows everything, read-only, and says to run `studio review` to
decide.
