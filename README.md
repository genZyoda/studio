# studio

A local video pipeline that turns a screen recording (with a camera and a mic) into a finished
video: dead air cut, private information blurred, a talking mascot over the camera, captions,
social clips, thumbnails and an upload kit. It is built so it can't take the machine down: one
heavy step at a time, a memory check before each, small chunks, models loaded once, and every
step's work saved on disk so nothing is lost if it stops.

Nothing is uploaded or posted. Everything stays in the work folder.

## Install

macOS on Apple silicon. Python 3.11+.

```sh
git clone git@github.com:genZyoda/studio.git && cd studio
python3 -m venv .venv && .venv/bin/pip install -e '.[privacy,dev]'
brew install ffmpeg-full auto-editor   # ffmpeg with libass, drawtext and VideoToolbox
```

Two heavy tools live in their own environments, because their dependencies clash:

| tool | used by | default location | override |
|---|---|---|---|
| mlx_whisper | transcribe | `~/tools/video-venv/bin/python` | `STUDIO_WHISPER_PYTHON` |
| LivePortrait (with `pretrained_weights`) | mascot | `~/tools/LivePortrait` and its `.venv` | `STUDIO_LIVEPORTRAIT_DIR`, `STUDIO_LIVEPORTRAIT_PYTHON` |
| ffmpeg | everything | `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` | `STUDIO_FFMPEG` |

## Use

```sh
studio make "~/Library/Application Support/so.cap.desktop/recordings/<recording>.cap" --mascot <name>
```

That creates `~/Movies/studio/<recording-name>/` and runs every step. Run it again any time:
finished steps are skipped, and only what depends on a change runs again.

- **Edit the video** by editing `plan/edit.json` in the work folder ([plan format](docs/plan-format.md)),
  or pass `--plan my-plan.json`. Without one you get the whole recording, tightened.
- **Review privacy**: `studio review <workdir>` opens the report. Red flags (keys, emails, IDs,
  phone numbers) are blurred automatically; undo any of them. Amber flags (addresses, private
  URLs, billing screens, your own private terms) are blurred unless you choose "Leave it".
  Choices save to `privacy/decisions.json`; the next `studio make` re-renders with them.
- **Run one step**: `studio step <name> <workdir>`. **See progress**: `studio status <workdir>`.
  **See time and memory per step**: `studio metrics <workdir>`.
- **Mascots**: `studio mascots` lists them; `studio mascots --add <name> --image open-mouth.png`
  adds one. Pick per video with `--mascot <name>` or `plan.mascot.name`. Mascots live in
  `~/Movies/studio/mascots/<name>/` (`STUDIO_MASCOTS`), never in this repository. Use an image
  with the mouth **open**: LivePortrait can close a mouth to follow the speaker but not open one.

Outputs: `out/video.mp4` (1080p, H.264 on VideoToolbox, -14 LUFS) and `out/video.srt`,
`clips/*-16x9.mp4` and `*-9x16.mp4`, `thumbs/*.jpg`, `kit/upload-kit.md`,
`privacy/report.html`.

## Steps

`prep-audio → transcribe → silence → timeline → audio → captions → privacy-scan →
privacy-report → mascot → render → clips → thumbnails → kit`

Each step reads files from the work folder and writes files into it, with no hidden state, so
the same steps can run elsewhere (a cloud runner) unchanged. The full contract, with every
step's inputs and outputs, is in [docs/steps.md](docs/steps.md).

## Cost and cloud

`studio estimate <recording>` prints, before anything runs, how long a video takes on this Mac
and what it would cost on rented machines. Nothing is contacted. `studio make --runner remote`
sends only the optional face-copy animation to a remote GPU worker; everything else stays
local. The options, the cost model and the design of a hosted service are in
[docs/cloud.md](docs/cloud.md).

## Memory rules

These exist because running several heavy video jobs at once (several LivePortrait processes,
a script pushing raw 1080p frames through numpy, ffmpeg encodes) can run even a large Mac out
of memory. The design is what keeps memory low; the checks are simple and happen once, before
a heavy step starts. There is no running watchdog.

1. **One heavy step at a time**, machine-wide: heavy steps take a lock
   (`~/Movies/studio/.heavy.lock`), even across terminals and agents.
2. **Room first**: before a heavy step starts, studio waits until no other heavy video process
   (LivePortrait, Whisper, auto-editor, ffmpeg) is running and there is enough free memory for
   the step plus a reserve kept for you (`STUDIO_RESERVE_GB`, default 8). It says what it's
   waiting for.
3. **Small pieces**: the mascot is animated only for the seconds it's on screen, at 15 fps and
   512 px, in 20-second chunks; audio is assembled segment by segment; the privacy scan reads
   reduced frames one at a time and only frames that changed.
4. **Models load once**: one LivePortrait process works through every chunk; one Whisper run
   transcribes the whole recording, cached.
5. **GPU memory capped**: PyTorch's MPS allocator is limited with
   `PYTORCH_MPS_HIGH_WATERMARK_RATIO` (`STUDIO_MPS_WATERMARK`, default 0.35).
6. **No extra passes**: blurs are timed ffmpeg filters inside the one final encode, and
   encoding runs on the GPU's media engine (VideoToolbox). ffmpeg threads are bounded
   (`STUDIO_FFMPEG_THREADS`).
7. **Work on disk, never in /tmp**: everything lives in the work folder and is written
   atomically, so a crash or restart loses nothing and the next run resumes.

## What it is built on

Open source first; studio is the glue.

| job | tool | why |
|---|---|---|
| dead air | [auto-editor](https://github.com/WyattBlue/auto-editor) | proven loudness-based cutting; studio adds a word guard from the transcript so cuts never clip a word |
| transcript, captions | [mlx-whisper](https://github.com/ml-explore/mlx-examples) | fast on Apple silicon, word timestamps |
| reading the screen | macOS Vision through [ocrmac](https://github.com/straussmaximilian/ocrmac) | built into the OS, accurate, fast, no model download |
| secrets | [detect-secrets](https://github.com/Yelp/detect-secrets) named detectors + token patterns | well-known token formats; its entropy plugins misfire on single OCR lines, so studio uses its own entropy check |
| phone numbers | [phonenumbers](https://github.com/daviddrysdale/python-phonenumbers) | real validation instead of a digit regex |
| talking mascot | [LivePortrait](https://github.com/KwaiVGI/LivePortrait) | drives a still image with the speaker's own face |
| everything video | ffmpeg (VideoToolbox, libass, delogo) | one pass, GPU encode |

Considered and not used: OpenScrub and
[ScreenSafe](https://github.com/xersbtt/ScreenSafe) blur PII in screen recordings, but each
re-encodes the whole video in its own pass and has no review step; studio needed the flags as
data (for a report and for filters inside the one final encode). Microsoft Presidio needs a
large spaCy model for what regexes and Vision already cover here.

Why Python: every heavy tool studio drives (mlx-whisper, LivePortrait, Vision through PyObjC)
is Python, and the core uses only the standard library, so a step runs in any container with
Python and ffmpeg.

## Develop

```sh
.venv/bin/pytest          # synthetic fixtures only: generated test patterns and tones
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

Never commit media, transcripts, screenshots or anything else from a real recording. Work
folders live outside the repository (`~/Movies/studio/`), and `.gitignore` blocks media files.
