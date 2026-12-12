# plan/edit.json

The editorial plan: what goes in the video and in what order. A person or an agent writes it
(`studio plan` prepares what an agent needs and checks what it writes; see
[planning.md](planning.md)); studio itself never guesses at editorial choices beyond tightening
pauses. Every moment is named in
**source seconds** (seconds into the recording), so the plan stays valid when the cut changes.

Without a plan, `studio make` writes a default one: the whole recording, tightened, no mascot
(the camera shows in its bubble). Its JSON Schema is `PLAN_SCHEMA` in `studio/planning.py`
(`studio plan` writes it to `plan/request/schema.json`).

```json
{
  "version": 1,
  "title": "Working title",

  "program": [
    {"type": "source", "name": "hook", "ranges": [[600.0, 608.5], [640.0, 655.0]]},
    {"type": "card", "name": "title", "duration": 3, "text": "Big title", "subtitle": "smaller line"},
    {"type": "source", "name": "body", "ranges": [[10.0, 700.0]],
     "exclude": [[50.0, 80.0], [200.0, 230.0]]},
    {"type": "card", "name": "onboarding", "duration": 5, "text": "Onboarding goes here", "background": "0xF5C400",
     "color": "black"}
  ],

  "cuts": [
    {"source_in": 120.0, "source_out": 131.5, "kind": "retake", "why": "restarts the sentence at 131.5"},
    {"source_in": 410.0, "source_out": 455.0, "kind": "tangent", "why": "aside about the weather"}
  ],

  "tighten": {"silence": true, "fillers": true, "threshold": 0.04, "margin": 0.2, "max_gap": 0.35},

  "mascot": {"name": "my-mascot", "mode": "lipsync", "parts": ["hook", "body"]},

  "captions": {"burn": false, "replace": {"acme widgets": "Acme Widgets"}},

  "privacy": {"pending": "blur", "manual": [{"t0": 300, "t1": 310, "x": 0, "y": 0, "w": 400, "h": 80}]},

  "output": {"file": "video.mp4", "video_bitrate": "10M"},

  "clips": [
    {"name": "teaser", "source_in": 640.0, "source_out": 655.0, "part": "body", "post": "Suggested post text",
     "hook": "The first line a viewer hears", "why": "why it would travel", "vertical": true,
     "focus": 0.7}
  ],

  "chapters": [
    {"title": "Intro", "source_time": 600.0, "part": "hook"},
    {"title": "Onboarding", "card": "onboarding"},
    {"title": "Part two", "source_time": 120.0, "part": "body"}
  ],

  "thumbnails": [{"source_time": 650.0, "part": "body", "text": "Short line", "why": "the dashboard, full screen"}],

  "youtube": {"titles": ["..."], "description": "...", "tags": ["..."]},

  "checks": [
    {"kind": "listen", "source_in": 640.0, "source_out": 652.0, "note": "Is the number in this sentence right?"},
    {"kind": "privacy", "source_in": 300.0, "source_out": 318.0, "note": "An account page is on screen",
     "box": [0, 60, 600, 700]}
  ],
  "tweets": ["draft one", "draft two"],

  "transcribe": {"model": "mlx-community/whisper-large-v3-turbo", "language": "en"}
}
```

## Fields

- **program** (required): parts in the order they play. A `source` part keeps its `ranges`
  minus its `exclude`s; the same source seconds may appear in two parts (a cold-open hook
  reused in the body). A `card` is a full-screen title for `duration` seconds.
- **cuts**: the editor's reasoned cuts, removed from every source part (on top of each part's
  `exclude`). Each has a `kind` (`retake`, `false-start`, `tangent`, `dead-end`, `repeat`,
  `dead-air`, `off-topic`, `private`, `other`) and a one-line `why`, so a person can review the
  edit. `studio plan --check` moves a cut edge that lands inside a word to that word's edge.
- **tighten**: removes dead air (auto-editor, `threshold` and `margin`) and filler words
  ("um", "uh"), but never cuts inside a word: every transcribed word is kept with a little
  padding, and pauses shorter than `max_gap` stay in.
- **mascot**: `"none"` means no mascot: the speaker's own camera shows in the bubble instead
  (as it does whenever no mascot is named), cut on exactly the same frames as the screen. With
  `parts`, the mascot shows on those parts and the camera on the others.
  `"camera": false` at the top level hides the bubble altogether. Otherwise `name` is a folder
  under the mascots folder. `parts` limits where it appears
  (default: every source part). It always sits where the recording's camera bubble sat (the
  bottom-right corner without a camera). `mode` is `lipsync` (default) or `liveportrait`.
  Lipsync settings: `fps` (30), `size` (512), `mouth_style` (`current`; also `mild`, `subtle`,
  `very-subtle`) for how much the mouth and head move, with any of its levers set on its own:
  `mouth_set` (`full`, or `gentle`: the same shapes opened far less, made once per mascot into
  `mouths-gentle/`; a mascot.json can give its own under `mouth_sets.gentle`, as `mouth_poses`
  does for the full set), `mouth_range` (`full`, `no-wide` never shows the widest mouth, `small`
  keeps to closed, slightly open and small open), `mouth_hold` (frames a mouth stays before it
  may change), `mouth_fade` (frames of crossfade between mouths; 0 cuts) and `bob_px` (head
  lift at full voice; 0 turns the head bob off). Styles:

  | style | set | range | hold | fade | bob_px |
  |---|---|---|---|---|---|
  | `current` | full | full | 1 | 0 | 8 |
  | `mild` | full | no-wide | 3 | 2 | 4 |
  | `subtle` | gentle | no-wide | 3 | 2 | 2 |
  | `very-subtle` | gentle | small | 4 | 3 | 0 |

  Other lipsync settings:
  `cue_seconds` (60) and `cue_jobs` (6) for how Rhubarb's reading is split, `recognizer`
  (`pocketSphinx` for English, `phonetic` for other languages). LivePortrait settings: `fps`
  (15), `size` (512), `chunk_seconds` (20), `driving_height` (360).
- **captions.burn**: burn captions into the video. The SRT sidecar is always written.
- **captions.replace**: fixes for names the transcriber gets wrong, `{"heard": "Right Name"}`;
  whole words, case-insensitive, applied to the video's captions and the clips'.
- **privacy.pending**: what to do with flags still waiting for review when rendering:
  `blur` (default, safe) or `keep`. `manual` adds blur boxes by hand (source seconds, screen
  pixels).
- **clips**: `hook` (the first line heard, word for word) and `why` (why it would travel) are
  for the person reviewing the picks; the render uses the times, `post` goes in the upload kit.
- **part** on clips, chapters and thumbnails picks which use of a moment you mean when the
  same source seconds appear in two parts.

## overlays

On-screen extras over the finished picture, each placed at a source moment for `duration`
seconds (default 3): `video` lays a short clip over the camera bubble (`crop` = `[x, y, w, h]`
of the clip to use, `clip_in` = where in the clip to start; a path relative to the work folder
or absolute), and `text` draws one line on a dark box (`position` `top`, `center` or `bottom`).
`part` picks which use of a moment you mean, as for clips.

```json
"overlays": [
  {"source_time": 116.1, "part": "body", "duration": 4.6, "video": "overlays/avatar.mp4",
   "crop": [1503, 663, 368, 368], "why": "what the avatar would have looked like"},
  {"source_time": 119.6, "part": "body", "duration": 4.0, "text": "a larger lift than I hoped :(",
   "position": "top"}
]
```

## checks

Moments the owner should look at before posting. Each shows in the **Needs you** list at the top
of the review page (`studio review`), with a button that plays it. `kind` is `listen` (hear the
wording), `check` (look before posting) or `privacy` (something on screen that may need a blur;
`box`, in screen pixels, suggests one). `source_out` defaults to six seconds after `source_in`.
An agent can also add checks after a plan is made, in `review/notes.json` (see
[review.md](review.md)).
