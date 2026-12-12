# studio

A local video pipeline that turns a screen recording (with a camera and a mic) into a finished
video: dead air cut, private information blurred, a talking mascot over the camera, captions,
social clips, thumbnails and an upload kit. It is built so it can't take the machine down: one
heavy step at a time, a memory check before each, small chunks, models loaded once, and every
step's work saved on disk so nothing is lost if it stops.

Nothing is uploaded or posted. Everything stays in the work folder.

## Install

Python 3.11+ and ffmpeg 7 or newer, built with libass (captions) and freetype (drawtext). Runs on
macOS, Linux and Windows.

```sh
git clone https://github.com/genZyoda/studio.git && cd studio
python3 -m venv .venv
.venv/bin/pip install -e '.[privacy,whisper,dev]'        # Windows: .venv\Scripts\pip install -e ".[privacy,whisper,dev]"
```

Then the system tools for your OS:

| | macOS (Homebrew) | Debian / Ubuntu | Fedora | Windows |
|---|---|---|---|---|
| ffmpeg (required) | `brew install ffmpeg-full` | `sudo apt install ffmpeg` | `sudo dnf install ffmpeg` (RPM Fusion) | `winget install Gyan.FFmpeg` or `choco install ffmpeg-full` |
| auto-editor (dead air) | `pipx install auto-editor` | `pipx install auto-editor` | `pipx install auto-editor` | `pipx install auto-editor` |
| OCR for the privacy scan | built in (Apple Vision, via the `privacy` extra) | `sudo apt install tesseract-ocr` | `sudo dnf install tesseract` | `winget install UB-Mannheim.TesseractOCR` or `choco install tesseract` |

Distribution ffmpeg packages older than 7.0 (Ubuntu 24.04 ships 6.1) can't read a filter graph
from a file; use a newer build there (a static build from
[ffmpeg.org/download](https://ffmpeg.org/download.html), or a PPA). `studio make` checks the
filters it needs and says how to get them when one is missing. On macOS, studio prefers the
`ffmpeg` on `PATH` and falls back to Homebrew's `ffmpeg-full` when that one lacks libass or drawtext.

Optional tools, each in its own environment because their dependencies clash. Defaults are under
`~/tools` (`STUDIO_TOOLS_DIR`); each has its own override:

| tool | used by | default location | override |
|---|---|---|---|
| Whisper: [mlx-whisper](https://github.com/ml-explore/mlx-examples) on Apple silicon, [faster-whisper](https://github.com/SYSTRAN/faster-whisper) elsewhere (the `whisper` extra installs the right one) | transcribe | this Python if it has one, else `~/tools/video-venv` | `STUDIO_WHISPER_PYTHON`, `STUDIO_WHISPER_BACKEND=mlx\|faster` |
| [Rhubarb Lip Sync](https://github.com/DanielSWolf/rhubarb-lip-sync/releases) 1.14 (macOS, Linux and Windows builds; unpack the zip) | mascot (lipsync) | `~/tools/rhubarb/rhubarb` (`rhubarb.exe` on Windows), else `rhubarb` on `PATH` | `STUDIO_RHUBARB` |
| [LivePortrait](https://github.com/KwaiVGI/LivePortrait) (with `pretrained_weights`) | mascot: making a mascot's mouth set once; `liveportrait` mode | `~/tools/LivePortrait` and its `.venv` | `STUDIO_LIVEPORTRAIT_DIR`, `STUDIO_LIVEPORTRAIT_PYTHON` |
| ffmpeg | everything | `ffmpeg` on `PATH` | `STUDIO_FFMPEG`, `STUDIO_FFPROBE` |
| Tesseract | privacy scan off macOS | `tesseract` on `PATH` | `STUDIO_TESSERACT`; `STUDIO_OCR=tesseract` uses it on macOS too |

Rhubarb's macOS build is x86_64 and runs under Rosetta on Apple silicon
(`softwareupdate --install-rosetta`).

Video is encoded on the GPU when there is one that works: VideoToolbox on macOS, NVENC, Quick
Sync or VA-API on Linux and Windows (whichever `ffmpeg -encoders` lists and a test encode
accepts), else libx264 at a matching quality. `STUDIO_VIDEO_ENCODER=videotoolbox|nvenc|qsv|vaapi|x264`
forces one.

### Where things live

| | macOS | Linux | Windows | override |
|---|---|---|---|---|
| work folders (the studio root) | `~/Movies/studio` | `$XDG_VIDEOS_DIR/studio`, else `~/Videos/studio` | `%USERPROFILE%\Videos\studio` | `STUDIO_ROOT` |
| mascots | `<studio root>/mascots` | same | same | `STUDIO_MASCOTS` |
| your settings | `~/.config/studio/config.toml` | `$XDG_CONFIG_HOME/studio/config.toml` (`~/.config/...`) | `%APPDATA%\studio\config.toml` | `STUDIO_CONFIG` |
| Cap recordings | `~/Library/Application Support/so.cap.desktop/recordings` | (Cap has no Linux app) | `%APPDATA%\so.cap.desktop\recordings` | pass the folder |

### Platform support

- **macOS (Apple silicon)**: the primary platform, the full pipeline: VideoToolbox, Apple Vision OCR,
  mlx-whisper, and per-tool peak memory from `/usr/bin/time -l`.
- **Linux**: every step; the test suite runs on Ubuntu in CI. OCR is Tesseract, Whisper is
  faster-whisper (CPU, or CUDA), and encoding uses NVENC/Quick Sync/VA-API when present, else x264.
- **Windows**: every step; the test suite runs on Windows in CI, where tests that need POSIX
  signals or shell scripts as stand-in tools are skipped. Process listing uses psutil (installed
  automatically on Windows). Less used than the other two: reports welcome.

## Use

```sh
studio make <Cap recordings folder>/<recording>.cap --mascot <name>      # a Cap (cap.so) recording
studio init --screen screen.mp4 [--camera camera.mp4] [--mic mic.wav] --name demo   # or plain files
studio make <studio root>/demo
```

Any screen recording works: `studio init --screen` takes a screen video plus an optional separate
camera video and microphone track (without `--mic`, the screen file's own audio is used), from
OBS, QuickTime, Game Bar or anything else. `studio make` creates `<studio root>/<recording-name>/`
and runs every step. Run it again any time:
finished steps are skipped, and only what depends on a change runs again.

- **Let an agent edit it**: `studio plan <recording>` prepares what a model needs to decide the
  edit (the timed transcript, the pauses, screen frames and their text) in
  `plan/request/request.md`; the agent running studio (Claude Code, Codex, ... on your own
  subscription) writes `plan/draft.json`, and `studio plan <workdir> --check` validates it and
  installs it as `plan/edit.json`. It decides the cuts (retakes, false starts, tangents, each
  with its reason), chapters, X clips with their hook lines, titles, thumbnails and where the
  mascot appears. Then `studio make <workdir>`. See [docs/planning.md](docs/planning.md).
- **Or edit the video yourself** in `plan/edit.json` ([plan format](docs/plan-format.md)), or pass
  `--plan my-plan.json`. Without any plan you get the whole recording, tightened.
- **No mascot**: `--no-mascot` (or `"mascot": "none"` in the plan) shows your own camera in the
  bubble instead, cut on the same frames as the screen. In vertical (9:16) clips your face is a
  small window above the screen, and the screen fills most of the frame, zoomed to the part where
  things happen (or a clip's `"focus"`) so it reads on a phone; thumbnails draw it large in the
  corner with their text at the top.
- **Your default presenter**: set it once in your studio config (`~/.config/studio/config.toml`, or
  see [Where things live](#where-things-live); `STUDIO_CONFIG`), on your machine only:

  ```toml
  default_presenter = "camera"   # your own camera; or "mascot" (with default_mascot = "<name>"), or "none"
  ```

  Every plan that doesn't name a presenter then uses it: it's applied as the plan is read, never
  written into `plan/edit.json`, so changing the setting changes those videos on their next
  `studio make`. The plan request tells the agent too. `--mascot`, `--no-mascot`, `STUDIO_MASCOT`,
  or a mascot the plan names still wins. A recording without a camera track gets no bubble, and
  the render says why.
- **Review it**: `studio review <workdir>` opens one local page with everything the video needs
  from you, laid out like an editor's review tool: the video large, a timeline under it with a
  frame from every chapter and coloured lanes for the checks, privacy flags and clips, and beside
  it **Needs you**, one coloured card per open decision with a frame from that moment. Click a card
  to jump there; decide it and the next one is ready. The cards cover privacy flags not reviewed
  yet, moments a planner or agent marked "listen to this" or "check before posting", which edit to
  ship and which thumbnail to use. Below: the candidate edits side by side, the clips playing in a
  phone (9:16) or wide (16:9) frame with keep/drop, the thumbnails as they'd look in a feed, the
  upload kit as a YouTube watch page with copy buttons, the privacy report and the run's time and
  memory. Every choice saves to `review/decisions.json`, and the next `studio make` applies it: the
  picked edit renders, dropped clips aren't cut, the picked thumbnail goes in the kit as
  `kit/thumbnail.jpg`, blur boxes you draw join the manual blurs. Red privacy flags (keys, emails,
  IDs, phone numbers) are blurred automatically; undo any of them. Amber flags (addresses, private
  URLs, billing screens, your own private terms) are blurred unless you choose "Leave it".
  **Comments** go anywhere (press C while a video or clip plays, double-click the timeline, or the
  💬 on a clip, thumbnail, title, chapter or flag) and save to `review/requests.json`, each with
  its status (new, picked up, done with what changed); `review_on_comment` in your config runs your
  own command when new ones arrive, so an agent picks them up without you relaying them. With
  `privacy_mode = "flag"`, nothing is blurred until you choose **Blur it** on a flag: sightings of
  the same thing are one decision, riskiest first, and `studio export` refuses while one is open.
  `review_port` gives the page one address you can bookmark (`studio review --link` prints it).
  `studio make` ends with a short summary (how many things need you, new requests, the review
  command, the video's path) that an agent can paste as its whole status message;
  `studio review <workdir> --summary` prints it any time. `review/index.html` is the same page as
  a plain file, read-only. See [docs/review.md](docs/review.md).
- **One project, every video, with history**: a recording is one project, and everything made from
  it lives in its one work folder: the long cut and every clip (a long cut with three clips is four
  videos, all in the same folder). Every time a render or clip cut changes a video, the new version
  is kept in `history/<video>/v<n>.mp4` with when, why (`studio make --reason "..."`; renders the
  review page starts say "your decisions") and which steps re-ran. The newest 5 per video keep their
  files (`history_keep` in your config); the long cut's are hard links, so they cost no space until
  replaced. The review page's **Project** section shows each video with its versions (play any kept
  one) and, live, what's being made right now: the running step, how long it took last time, and
  which videos wait their turn. **All projects, live** (`/projects` on any review page) lists every
  project in the studio folder, the ones being made first, and opens any project's review page.
- **Review mode, no commands**: with `auto_review = true` in your studio config, every
  `studio make` opens the review page by itself, from a server running in the background.
  Decisions made on the page render by themselves in the background (no `studio make` to run),
  and a page already open never reloads under you: it keeps playing the version it loaded and
  offers the new one, which loads at the moment you were watching. `studio review --stop` stops it (it also stops after a
  few hours with no page open).
- **Run one step**: `studio step <name> <workdir>`. **See progress**: `studio status <workdir>`.
  **See time and memory per step**: `studio metrics <workdir>`.
- **Mascots**: `studio mascots` lists them; `studio mascots --add <name> --image open-mouth.png
  --still closed-mouth.png` adds one. Pick per video with `--mascot <name>` or
  `plan.mascot.name`. Mascots live in `<studio root>/mascots/<name>/` (`STUDIO_MASCOTS`),
  never in this repository. Two ways to make it talk (`--mascot-mode` or `plan.mascot.mode`):
  - `lipsync` (default): 2D lip-sync from the audio. Rhubarb Lip Sync reads the program audio
    (with the transcript, for accuracy) into mouth shapes; each frame shows one mouth drawing,
    and the head lifts a few pixels with the voice. A few CPU-minutes for a whole video, and no
    camera needed. The mouth drawings are made once per mascot, the first time it's used:
    LivePortrait poses the image's own open mouth (a few seconds) and lays each pose over the
    closed-mouth image, so every drawing is the same art; they're kept in the mascot's
    `mouths/` folder. To use your own drawings instead, list them in `mascot.json` as
    `"mouths": {"X": ..., "B": ..., "C": ..., "D": ..., "E": ..., "F": ...}` (X closed, B
    slightly open with teeth, C open, D wide, E rounded, F puckered; opaque images with the
    same framing).
  - `liveportrait`: the speaker's own face drives the mascot. Richer motion, but minutes of
    GPU per ten seconds of video, and it needs the camera track.

  Work folders made before lip-sync existed switch to it on their next `make` (it then needs
  Rhubarb, and LivePortrait once for the mascot's mouth set); add `"mode": "liveportrait"` to
  `plan.mascot` to keep the old behaviour.

  Either way, use an image with the mouth **open** (LivePortrait can close a mouth but not open
  one) and, ideally, the same art with it closed as the still.

Outputs: `out/video.mp4` (1080p H.264, on the GPU when there is one, -14 LUFS) and `out/video.srt`,
`clips/*-16x9.mp4` and `*-9x16.mp4`, `thumbs/*.jpg`, `kit/upload-kit.md`,
`privacy/report.html`.

## Steps

`prep-audio → transcribe → cap → silence → timeline → audio → captions → privacy-scan → look →
privacy-report → mascot → render → clips → thumbnails → kit` (`look` runs only while a plan is
being requested; `cap` only for Cap recordings)

**Cap's own AI output.** When a Cap recording has been shared, Cap has already transcribed it and
written a title, a summary and chapters. The `cap` step fetches them (two small downloads per
take, a couple of seconds) into `cap/`, moved onto the source timeline when several takes are
joined (`offsets.json` beside the source). They're the first draft for everything that isn't a
cut: the plan request's chapters, description and clip candidates, the kit when the plan has
none, and `cap/summary.md` and `cap/transcript.vtt` for a writer. Word-level Whisper still decides
every cut. A recording that was never shared falls back cleanly.

**Taste.** Every review choice can be kept as training data for the owner's editing taste, in a
database of their own: see [docs/taste.md](docs/taste.md).

Each step reads files from the work folder and writes files into it, with no hidden state, so
the same steps can run elsewhere (a cloud runner) unchanged. The full contract, with every
step's inputs and outputs, is in [docs/steps.md](docs/steps.md).

## Cost and cloud

`studio estimate <recording>` prints, before anything runs, how long a video takes on this machine
(from figures measured on an Apple-silicon Mac) and what it would cost on rented machines. Nothing is contacted. `studio make --runner remote`
sends only the optional face-copy animation to a remote GPU worker; everything else stays
local. The options, the cost model and the design of a hosted service are in
[docs/cloud.md](docs/cloud.md).

## Memory rules

These exist because running several heavy video jobs at once (several LivePortrait processes,
a script pushing raw 1080p frames through numpy, ffmpeg encodes) can run even a large machine
out of memory. The design is what keeps memory low; the checks are simple and happen once, before
a heavy step starts. There is no running watchdog.

1. **One heavy step at a time**, machine-wide: heavy steps take a lock
   (`<default studio root>/.heavy.lock`, or `STUDIO_LOCK`), even across terminals and agents.
2. **Room first**: before a heavy step starts, studio waits until no other heavy video process
   (LivePortrait, Whisper, auto-editor, ffmpeg) is running and there is enough free memory for
   the step plus a reserve kept for you (`STUDIO_RESERVE_GB`, default 8). It says what it's
   waiting for.
3. **Small pieces**: the mascot talks only for the seconds it's on screen: lip-sync cues are read
   in pieces of at most a minute (a few ~200 MB Rhubarb processes side by side) and the track is
   a handful of pre-scaled frames piped into one encode; LivePortrait mode animates 20-second
   chunks at 15 fps and 512 px; audio is assembled segment by segment; the privacy scan reads
   reduced frames one at a time and only frames that changed.
4. **Models load once**: one LivePortrait process works through every chunk; one Whisper run
   transcribes the whole recording, cached.
5. **GPU memory capped**: PyTorch's MPS allocator is limited with
   `PYTORCH_MPS_HIGH_WATERMARK_RATIO` (`STUDIO_MPS_WATERMARK`, default 0.35).
6. **No extra passes**: blurs are timed ffmpeg filters inside the one final encode, and
   encoding runs on the GPU's media engine when there is one. ffmpeg threads are bounded
   (`STUDIO_FFMPEG_THREADS`).
7. **Work on disk, never in a temp folder**: everything lives in the work folder and is written
   atomically, so a crash or restart loses nothing and the next run resumes.

## What it is built on

Open source first; studio is the glue.

| job | tool | why |
|---|---|---|
| dead air | [auto-editor](https://github.com/WyattBlue/auto-editor) | proven loudness-based cutting; studio adds a word guard from the transcript so cuts never clip a word |
| transcript, captions | [mlx-whisper](https://github.com/ml-explore/mlx-examples) on Apple silicon, [faster-whisper](https://github.com/SYSTRAN/faster-whisper) elsewhere | fast, word timestamps |
| reading the screen | macOS Vision through [ocrmac](https://github.com/straussmaximilian/ocrmac); [Tesseract](https://github.com/tesseract-ocr/tesseract) elsewhere | Vision: built into the OS, accurate, fast, no model download |
| secrets | [detect-secrets](https://github.com/Yelp/detect-secrets) named detectors + token patterns | well-known token formats; its entropy plugins misfire on single OCR lines, so studio uses its own entropy check |
| phone numbers | [phonenumbers](https://github.com/daviddrysdale/python-phonenumbers) | real validation instead of a digit regex |
| talking mascot | [Rhubarb Lip Sync](https://github.com/DanielSWolf/rhubarb-lip-sync) | proven audio-to-mouth-shape timing (the standard for 2D animation), small and CPU-only |
| mascot mouth drawings, `liveportrait` mode | [LivePortrait](https://github.com/KwaiVGI/LivePortrait) | poses the mascot's own mouth once; or drives it with the speaker's face |
| everything video | ffmpeg (libass, delogo; VideoToolbox, NVENC, Quick Sync, VA-API or x264) | one pass, GPU encode where there is one |

Considered and not used: OpenScrub and
[ScreenSafe](https://github.com/xersbtt/ScreenSafe) blur PII in screen recordings, but each
re-encodes the whole video in its own pass and has no review step; studio needed the flags as
data (for a report and for filters inside the one final encode). Microsoft Presidio needs a
large spaCy model for what regexes and Vision already cover here.

Why Python: every heavy tool studio drives (Whisper, LivePortrait, Vision through PyObjC)
is Python, and the core uses only the standard library, so a step runs in any container with
Python and ffmpeg.

## Develop

```sh
.venv/bin/pytest          # synthetic fixtures only: generated test patterns and tones
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

CI (`.github/workflows/test.yml`) runs both on Ubuntu, macOS and Windows. Platform-specific code
lives in `studio/platforms.py` (folders, file locks, processes, memory), `studio/encoders.py`
(the H.264 encoder) and `studio/ocr.py` (Vision or Tesseract); the rest of studio calls those.

Never commit media, transcripts, screenshots or anything else from a real recording. Work
folders live outside the repository (in the studio root), and `.gitignore` blocks media files.
