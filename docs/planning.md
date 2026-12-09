# Planning the edit with a model

studio decides the edit itself. The decisions (what to cut and why, chapters, X clips, titles,
thumbnails, where the mascot appears) come from a model, but studio never calls one: the
intelligence runs in the agent already running studio, on the owner's own subscription. studio
prepares what the model needs, checks what it writes, and renders from it.

## End to end, unattended

```sh
studio plan "<recording>.cap"                    # 1. transcript, privacy scan, frames -> the request
# 2. the agent reads plan/request/request.md (and the frames it lists) and writes plan/draft.json
studio plan <workdir> --check                    # 3. validate; installs plan/edit.json on success
studio make <workdir>                            # 4. render, clips, thumbnails, upload kit
studio review <workdir>                          # 5. the owner decides on one page (docs/review.md)
```

Step 2 is the agent's own work. Any agent that can read a file, look at an image and write JSON
can do it; the request carries its own instructions and the schema. When `--check` reports
problems, the agent fixes the draft and checks again; when it prints `plan OK`, the plan is
installed (the previous `plan/edit.json`, if different, is kept as `plan/edit.prev.json`).
Nothing is uploaded or posted at any point.

Add `--no-mascot` to `studio make` (or let the plan say `"mascot": "none"`) to show the
speaker's camera instead of a mascot. With `default_presenter` in the owner's
`~/.config/studio/config.toml` (see the README), the request tells the agent who presents by
default, and `--check` says what an open draft will get (the default is applied as the plan is
read, never written into it).

## What the request holds

`plan/request/request.md`, about 2 kB per minute of recording:

- **The transcript as timed lines**: one line per phrase, `[start–end]` in source seconds, with
  pauses of 1.5 s or more marked between them. A line the privacy rules flag (a key, an email, a
  phone number, one of the owner's private terms read aloud) shows as `[private: ...]`.
- **The screen**: how often it changed, minute by minute (from the privacy scan's sampled
  frames, which are kept only when the screen changed), and up to 48 frames to look at (the
  `look` step: screen changes plus at least one a minute, 960 px wide, in `look/frames/`), each
  with the text Apple Vision read off it. Every region the privacy scan flagged at that moment,
  and every manual blur box, is painted black on the frame before it is saved or read, whatever
  the owner later decides about the flag. Only lines new since the previous frame are listed, so
  browser tabs and menus aren't repeated. Any line the privacy rules flag (keys, emails, phone
  numbers, the owner's private terms) is replaced with `[private: ...]` before it is stored. A
  new private term makes the frames be read again.
- **What to decide** and **the plan's JSON Schema** (`PLAN_SCHEMA` in `studio/planning.py`).

The frames and their text stay in the work folder. The request is read by the agent the owner is
already running, so it goes nowhere a transcript wouldn't.

## What `--check` checks

- The plan is version 1, has a program, and every range is inside the recording (a range ending
  up to half a second past the end is clamped).
- Every cut has a `kind` and a `why`. Cut and range edges that land inside a word move to the
  word's edge: a kept range never clips a word, and a cut takes a word whole or leaves it whole.
- Clips are 5 to 180 s and at least 80% inside the kept seconds; a missing `hook`, `why` or
  `post` is a note, not an error.
- Chapters and thumbnails sit in the kept seconds. One just before a kept stretch (up to 2 s, as
  happens when a cut edge moves to a word) moves onto it, with a note.
- The mascot is `"none"` or an installed one, its mode is known, and the parts it names exist.
- Card colours are plain colour names or hex, and `output.file` is a bare file name.
- Each check (`checks`, moments for the owner to look at or listen to) has a known `kind`, a time
  inside the recording and a `note`.
- What the owner already decided on the review page is reported: clips that stay dropped, a pick
  of another edit (which then renders instead), privacy choices that carry over.
- Settings the owner set in the current `plan/edit.json` that aren't editorial (`privacy`, with
  its manual blurs, `output`, `captions`, `transcribe`, `look`, `camera`, `tighten`, and the
  mascot's mode and settings) carry over into the installed plan unless the draft sets them.

`--out plan/auto.json` installs somewhere else (for comparing). `--compare A B` shows what two
plans keep and cut (in source seconds, before tightening, with what was said in each stretch
that only one keeps) and how their clip picks line up.

## The paid path (`--planner api`), not built

A hosted service would call a model per video instead. `studio plan --planner api` only prints
what that would cost and stops; studio holds no API key and spends nothing. With a 25-minute
recording (about 45k tokens in with the frames, about 20k out with the model's thinking): about
$0.58 a video on Claude Opus 5.5, $0.29 on Claude Sonnet 5.5, $0.01 on Claude Haiku 5.5
(prices checked December 2026; `studio estimate` prints it for any recording).
