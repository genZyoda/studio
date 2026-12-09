# plan/edit.json

The editorial plan: what goes in the video and in what order. A person or an agent writes it;
studio never guesses at editorial choices beyond tightening pauses. Every moment is named in
**source seconds** (seconds into the recording), so the plan stays valid when the cut changes.

Without a plan, `studio make` writes a default one: the whole recording, tightened, no mascot.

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

  "tighten": {"silence": true, "fillers": true, "threshold": 0.04, "margin": 0.2, "max_gap": 0.35},

  "mascot": {"name": "my-mascot", "mode": "lipsync", "parts": ["hook", "body"]},

  "captions": {"burn": false, "replace": {"acme widgets": "Acme Widgets"}},

  "privacy": {"pending": "blur", "manual": [{"t0": 300, "t1": 310, "x": 0, "y": 0, "w": 400, "h": 80}]},

  "output": {"file": "video.mp4", "video_bitrate": "10M"},

  "clips": [
    {"name": "teaser", "source_in": 640.0, "source_out": 655.0, "part": "body", "post": "Suggested post text",
     "vertical": true}
  ],

  "chapters": [
    {"title": "Intro", "source_time": 600.0, "part": "hook"},
    {"title": "Onboarding", "card": "onboarding"},
    {"title": "Part two", "source_time": 120.0, "part": "body"}
  ],

  "thumbnails": [{"source_time": 650.0, "part": "body", "text": "Short line"}],

  "youtube": {"titles": ["..."], "description": "...", "tags": ["..."]},
  "tweets": ["draft one", "draft two"],

  "transcribe": {"model": "mlx-community/whisper-large-v3-turbo", "language": "en"}
}
```

## Fields

- **program** (required): parts in the order they play. A `source` part keeps its `ranges`
  minus its `exclude`s; the same source seconds may appear in two parts (a cold-open hook
  reused in the body). A `card` is a full-screen title for `duration` seconds.
- **tighten**: removes dead air (auto-editor, `threshold` and `margin`) and filler words
  ("um", "uh"), but never cuts inside a word: every transcribed word is kept with a little
  padding, and pauses shorter than `max_gap` stay in.
- **mascot**: `name` is a folder under the mascots folder. `parts` limits where it appears
  (default: every source part). It always sits where the recording's camera bubble sat (the
  bottom-right corner without a camera). `mode` is `lipsync` (default) or `liveportrait`.
  Lipsync settings: `fps` (30), `size` (512), `bob_px` (8; 0 turns the head bob off),
  `cue_seconds` (60) and `cue_jobs` (6) for how Rhubarb's reading is split, `recognizer`
  (`pocketSphinx` for English, `phonetic` for other languages). LivePortrait settings: `fps`
  (15), `size` (512), `chunk_seconds` (20), `driving_height` (360).
- **captions.burn**: burn captions into the video. The SRT sidecar is always written.
- **captions.replace**: fixes for names the transcriber gets wrong, `{"heard": "Right Name"}`;
  whole words, case-insensitive, applied to the video's captions and the clips'.
- **privacy.pending**: what to do with flags still waiting for review when rendering:
  `blur` (default, safe) or `keep`. `manual` adds blur boxes by hand (source seconds, screen
  pixels).
- **part** on clips, chapters and thumbnails picks which use of a moment you mean when the
  same source seconds appear in two parts.
