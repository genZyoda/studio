# The step interface

`studio` is a chain of steps. Each step reads files from a recording's work folder and writes
files back into it. There is no hidden state: no database, no daemon, no global cache. That is
what lets a step run on this machine or on a cloud runner unchanged: ship its inputs, run it, ship
its outputs back.

```
studio step <name> <workdir>          # run one step (skips itself if already done)
studio step <name> <workdir> --force  # run it again anyway
studio status <workdir>               # done / stale / todo for every step
```

## The work folder

```
<workdir>/
  source.json                 what the recording is made of (studio init)
  plan/edit.json              the editorial plan (a person or an agent writes it; see plan-format.md)
  plan/request/               what the planning agent reads (`studio plan`; see planning.md)
  review/decisions.json       the owner's choices on the review page (docs/review.md)
  review/notes.json           checks an agent wants the owner to look at (docs/review.md)
  privacy/decisions.json      the privacy choices the render reads (kept in step with review/decisions.json)
  audio/  transcript/  cut/  captions/  privacy/  mascot/  render/  out/  clips/  thumbs/  kit/
  metrics/<step>.json         time and peak memory of each run of a step
  logs/<step>.log             every tool's stderr
  .studio/done/<step>.json    fingerprint of what the step was built from
```

`source.json` holds absolute paths to the media (`screen`, `camera`, `mic`), their sizes and
the recording's duration. A cloud runner rewrites those paths to wherever it put the files.

## Steps

| step | heavy | reads | writes |
|---|---|---|---|
| prep-audio | no | source.json, mic (or screen audio) | audio/mic48k.wav, audio/mic16k.wav |
| transcribe | yes, ~7 GB | audio/mic16k.wav | transcript/words.json (Whisper JSON, word timestamps) |
| cap | no (network) | the Cap recordings' recording-meta.json | cap/cap.json, cap/transcript.vtt, cap/summary.md (Cap's own transcript, summary and chapters, source seconds) |
| silence | yes, ~1.5 GB | audio/mic48k.wav | cut/speech.json (auto-editor's loud sections, seconds) |
| timeline | no | source.json, plan/edit.json, transcript/words.json, cut/speech.json | cut/timeline.json |
| audio | no | audio/mic48k.wav, cut/timeline.json | audio/program.wav, audio/loudness.json |
| captions | no | cut/timeline.json, transcript/words.json | captions/program.srt, captions/program.ass, out/video.srt |
| privacy-scan | yes, ~2 GB | screen | privacy/flags.json (+ frames/ with flagged frames only, hits.jsonl) |
| look | yes, ~1 GB (only while a plan is requested) | screen, privacy/frames.json | look/frames.json (frame times and their redacted screen text), look/frames/*.jpg |
| privacy-report | no | privacy/flags.json, cut/timeline.json (optional) | privacy/report.html, privacy/thumbs/ |
| mascot | yes, ~3 GB (lipsync) or ~6 GB (liveportrait) | lipsync: cut/timeline.json, audio/program.wav, transcript/words.json, mascot images; liveportrait: cut/timeline.json, camera, mascot images | mascot/track.mp4 (program length; 30 fps lipsync, 15 fps liveportrait), mascot/track.json |
| render | yes, ~4 GB | screen, cut/timeline.json, audio/program.wav, audio/loudness.json, mascot/track.mp4 (or the camera, with no mascot), privacy/flags.json + decisions.json, captions/program.ass (if burned) | out/video.mp4, render/render.json |
| clips | yes, ~2 GB | out/video.mp4, cut/timeline.json, transcript/words.json (with the camera and no mascot, the 9:16 clips also re-cut the screen and camera for their seconds, with the render's own graph) | clips/*.mp4, clips/clips.json |
| thumbnails | no | out/video.mp4, cut/timeline.json | thumbs/*.jpg, thumbs/thumbnails.json |
| kit | no | cut/timeline.json, plan/edit.json, clips/clips.json, thumbs/thumbnails.json | kit/upload-kit.md |

"Heavy" steps take the machine-wide lock and check memory before starting (see the README).
The memory figures are what the step asks to have free on top of the reserve.

## When a step is skipped

A step's fingerprint is a hash of its input files (small files fully, large media by size,
first MB and last MB) and of its parameters (the parts of the plan it uses). If
`.studio/done/<step>.json` holds the same fingerprint and every output exists, the step is
skipped. So editing the plan's clip list re-runs only `clips` and `kit`; confirming a privacy
flag re-runs only `render` and what reads its output.

Every output is written to a `.part` file and renamed when complete, so a crash never leaves a
half-written file that looks finished. Long steps also resume inside themselves:
`privacy-scan` keeps the frames it already read in `hits.jsonl`, and `mascot` names each
piece of lip-sync cues (or animated LivePortrait chunk) by a hash of its content, so a stopped
run picks up at the next piece and a changed cut only redoes the pieces that changed.

## The timeline contract

`cut/timeline.json` is the one file every later step reads:

```json
{
  "version": 1,
  "quantum": 0.0666667,
  "duration": 690.0,
  "source_duration": 720.0,
  "items": [
    {"type": "source", "name": "hook", "segments": [{"src_start": 600.0, "src_end": 608.4, "prog_start": 0.0}]},
    {"type": "card", "name": "title", "prog_start": 23.4, "duration": 3.0, "text": "...", "subtitle": "..."},
    {"type": "source", "name": "body", "segments": [{"src_start": 10.0, "src_end": 18.4, "prog_start": 26.4}]}
  ]
}
```

- `src_*` are seconds in the recording, `prog_*` seconds in the finished video.
- Every boundary sits on the quantum (1/15 s), so the screen (30 fps), the mascot (15 or 30 fps) and
  the audio (48 kHz) cut on the same instants and never drift.
- Anything else that names a moment (clips, chapters, thumbnails, privacy flags) does so in
  source seconds, so it survives a re-cut; `studio.timeline.to_program` and `map_range` turn
  those into video times.

## Metrics

`studio make` runs each step in its own process, and on macOS it and each tool a step starts run
under `/usr/bin/time -l`. `metrics/<step>.json` records wall time, the largest tool's peak memory
footprint (macOS only; on Apple silicon this includes GPU memory), the step process's own peak,
and the free-memory percentage before and after (macOS's `memory_pressure` figure, elsewhere the
available share of total memory). `studio metrics <workdir>`
prints them as a table.
