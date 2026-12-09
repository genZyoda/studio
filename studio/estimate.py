"""How long a video takes and what it costs, before it runs (`studio estimate`).

Two mascot styles:

- **lip-sync** (the default): mouth shapes timed from the audio and composited by ffmpeg. CPU
  only, seconds per minute of video. No GPU anywhere.
- **face-copy** (optional premium): LivePortrait copies the speaker's face onto the mascot. It
  needs a GPU to be practical, and with `--runner remote` only that animation leaves the Mac.

Three places a video can be made: this Mac, this Mac plus a rented GPU for face-copy, or a
hosted service where every step runs on rented machines (to price a paid service).

Every number carries its basis: "measured" (timed on a real run), "published" (a provider's
or project's own page, or studio's own setting), or "estimated" (an assumption to replace with
a measurement). Prices were checked in December 2026; confirm on the live pricing pages before
relying on them. This module only does arithmetic: it never contacts a provider.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Basis = Literal["measured", "published", "estimated"]
Style = Literal["lipsync", "face-copy"]


@dataclass(frozen=True)
class Figure:
    value: float
    basis: Basis
    source: str


MAC_RUN = "one 24.9-min recording on a 36 GB Apple silicon Mac, December 2026"

# --- Shape of a video ---------------------------------------------------------------------------
PROGRAM_RATIO = Figure(0.79, "measured", f"cut length / recording length, {MAC_RUN}")
MASCOT_FPS = Figure(15.0, "published", "studio renders the mascot at 15 fps (steps/mascot.py)")

# --- CPU work, per minute, on a 4-vCPU reference machine --------------------------------------
# A machine with more vCPUs divides these by its `speed`.
OCR_S_PER_MIN = Figure(
    18.0, "estimated", "privacy scan: ~1.2 sampled frames/s of video, ~4 frames/s OCR on 4 vCPU"
)
LIPSYNC_S_PER_MIN = Figure(
    30.0,
    "estimated",
    "Rhubarb's mouth cues took 122 CPU-s per video-minute, one thread per piece (measured on the Mac "
    "under Rosetta: 3030 CPU-s for 24.9 min), split across 4 vCPU",
)
RENDER_S_PER_PROGRAM_MIN = Figure(
    60.0, "estimated", "software x264 1080p render, clips and thumbnails on 4 vCPU (about real time)"
)
TRANSCRIBE_USD_PER_MIN = Figure(
    0.0005, "published", "Cloudflare Workers AI whisper-large-v3-turbo, per audio minute"
)
TRANSCRIBE_X_HOSTED = Figure(30.0, "estimated", "Workers AI on 30 s chunks in parallel")

# --- On this Mac ---------------------------------------------------------------------------------
MAC_TRANSCRIBE_X = Figure(29.5, "measured", f"mlx_whisper took 50.6 s, {MAC_RUN}")
MAC_OCR_S_PER_MIN = Figure(13.4, "measured", f"Vision OCR privacy scan took 334 s, {MAC_RUN}")
MAC_LIPSYNC_S_PER_MIN = Figure(
    26.9, "measured", f"lip-sync mascot 659 s (6 Rhubarb pieces at a time) + track encode 10 s, {MAC_RUN}"
)
MAC_RENDER_S_PER_PROGRAM_MIN = Figure(
    11.7, "measured", f"VideoToolbox render 170 s + clips 59 s for a 19.6-min cut, {MAC_RUN}"
)
MAC_FACECOPY_FPS = Figure(
    1.8, "measured", f"LivePortrait on MPS, median 167 s per 300-frame chunk, {MAC_RUN}"
)

# --- GPU face-copy ------------------------------------------------------------------------------
GPU_FPS_SOURCE = (
    "LivePortrait paper: 12.8 ms/frame model-only on an RTX 4090 (78 fps); end to end taken as ~1/3 of that, "
    "scaled by fp16 throughput for other cards (LivePortrait's README puts Apple silicon ~20x behind a 4090)"
)
MODEL_LOAD_S = Figure(20.0, "estimated", "LivePortrait weights from a cached volume, once per job")
RETRY_RATE = Figure(0.10, "estimated", "share of jobs that fail once and rerun in full")

# --- Storage, transfer, payment -----------------------------------------------------------------
UPLOAD_MB_PER_MIN = Figure(120.0, "estimated", "screen + camera + mic at 1080p; real sizes used when known")
DRIVING_MB_PER_MIN = Figure(4.0, "estimated", "360p driving clips at 15 fps, only the kept seconds")
OUTPUT_MB_PER_MIN = Figure(30.0, "estimated", "finished video, clips and thumbnails")
R2_USD_PER_GB_MONTH = Figure(0.015, "published", "Cloudflare R2 standard storage")
R2_CLASS_A_USD = Figure(4.50 / 1e6, "published", "Cloudflare R2 Class A operation")
R2_CLASS_B_USD = Figure(0.36 / 1e6, "published", "Cloudflare R2 Class B operation")
EGRESS_USD_PER_GB = Figure(0.0, "published", "Cloudflare R2 has no egress fees")
INPUT_DAYS, OUTPUT_DAYS, PART_MB = 1.0, 7.0, 100.0

TARGET_MARGIN = Figure(3.0, "estimated", "3x cost: covers failures, free trials and support")
CARD_FEE_PCT = Figure(0.029, "published", "Stripe card fee 2.9%")
CARD_FEE_FIXED_USD = Figure(0.30, "published", "Stripe card fee $0.30 per charge")
VIDEOS_PER_CHARGE = Figure(5.0, "estimated", "credits sold in bundles of about 5 videos")
MIN_PRICE_USD = 1.00


@dataclass(frozen=True)
class CpuOffer:
    key: str
    label: str
    usd_per_s: Figure  # everything the machine costs per second while it runs
    speed: float  # work rate relative to the 4-vCPU reference
    cold_start_s: Figure
    min_billed_s: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class GpuOffer:
    key: str
    label: str
    usd_per_s: Figure  # GPU plus any CPU/RAM billed next to it
    fps: Figure  # LivePortrait end to end
    cold_start_s: Figure
    min_billed_s: float = 0.0


CF_STANDARD_4 = Figure(
    4 * 0.000020 + 12 * 0.0000025 + 20 * 0.00000007,
    "published",
    "Cloudflare Containers standard-4 (4 vCPU, 12 GiB, 20 GB): $0.000020/vCPU-s active, "
    "$0.0000025/GiB-s, $0.00000007/GB-s; Workers Paid includes 375 vCPU-min and 25 GiB-h a month",
)
CPU_OFFERS: tuple[CpuOffer, ...] = (
    CpuOffer(
        key="cf-containers",
        label="Cloudflare Containers standard-4",
        usd_per_s=CF_STANDARD_4,
        speed=1.0,
        cold_start_s=Figure(5.0, "estimated", "container start from a cached image"),
        note="on the existing Cloudflare account, next to R2 and Workers AI",
    ),
    CpuOffer(
        key="modal-cpu",
        label="Modal CPU (8 vCPU, 16 GiB)",
        usd_per_s=Figure(
            4 * 0.0000131 + 16 * 0.00000222, "published", "Modal: $0.0000131/core-s, $0.00000222/GiB-s"
        ),
        speed=2.0,
        cold_start_s=Figure(5.0, "estimated", "container start from a cached image"),
    ),
    CpuOffer(
        key="hetzner-ccx33",
        label="Hetzner CCX33 VM (8 vCPU), hourly",
        usd_per_s=Figure(
            0.2233 / 3600, "published", "Hetzner CCX33 on-demand, third-party tracker, July 2026"
        ),
        speed=2.0,
        cold_start_s=Figure(60.0, "estimated", "VM boot and image pull"),
        min_billed_s=3600.0,
        note="a full hour billed per job (modelled as per second after the first hour)",
    ),
)

MODAL_SIDECAR = 4 * 0.0000131 + 16 * 0.00000222
GPU_OFFERS: tuple[GpuOffer, ...] = (
    GpuOffer(
        "modal-l4",
        "Modal L4",
        Figure(0.000222 + MODAL_SIDECAR, "published", "Modal L4 $0.000222/s plus 4 cores and 16 GiB"),
        Figure(11.0, "estimated", GPU_FPS_SOURCE),
        Figure(15.0, "estimated", "container start"),
    ),
    GpuOffer(
        "modal-a10",
        "Modal A10",
        Figure(0.000306 + MODAL_SIDECAR, "published", "Modal A10 $0.000306/s plus 4 cores and 16 GiB"),
        Figure(14.0, "estimated", GPU_FPS_SOURCE),
        Figure(15.0, "estimated", "container start"),
    ),
    GpuOffer(
        "runpod-l4",
        "RunPod Serverless 24 GB (flex)",
        Figure(0.00019, "published", "RunPod serverless, 24 GB flex worker"),
        Figure(11.0, "estimated", GPU_FPS_SOURCE),
        Figure(30.0, "estimated", "FlashBoot ~1 s warm; a cold image pull is longer"),
    ),
    GpuOffer(
        "runpod-4090",
        "RunPod Serverless RTX 4090 (flex)",
        Figure(0.00031, "published", "RunPod serverless, 24 GB PRO flex worker"),
        Figure(25.0, "estimated", GPU_FPS_SOURCE),
        Figure(30.0, "estimated", "FlashBoot ~1 s warm; a cold image pull is longer"),
    ),
    GpuOffer(
        "aws-g6",
        "AWS g6.xlarge L4 VM",
        Figure(0.8048 / 3600, "published", "AWS g6.xlarge on-demand, us-east-1"),
        Figure(11.0, "estimated", GPU_FPS_SOURCE),
        Figure(180.0, "estimated", "VM boot and image pull"),
        min_billed_s=60.0,
    ),
)


# --- Planning the edit with a model ------------------------------------------------------------
# By default the agent running studio writes the plan on the owner's own subscription: $0 extra.
# `--planner api` (a hosted service) would call a model per video; these price that call.
PLAN_TEXT_TOKENS_PER_MIN = Figure(
    425.0,
    "measured",
    f"plan request transcript and screen text, 42 kB at about 4 characters a token, {MAC_RUN}",
)
PLAN_TEXT_TOKENS_FIXED = Figure(1800.0, "measured", "instructions and the plan's JSON schema in the request")
PLAN_FRAMES = Figure(48.0, "published", "studio's look step: at most 48 frames a video")
IMAGE_TOKENS = Figure(691.0, "published", "Claude vision: about width x height / 750 tokens; 960x540 frames")
PLAN_OUTPUT_TOKENS = Figure(
    20000.0, "estimated", "the plan JSON (~6k tokens) plus the model's thinking before it"
)
PLAN_MODELS: tuple[tuple[str, Figure, Figure], ...] = (
    (
        "Claude Opus 5.5",
        Figure(4.0, "published", "Anthropic API, $ per million input tokens"),
        Figure(20.0, "published", "Anthropic API, $ per million output tokens"),
    ),
    (
        "Claude Sonnet 5.5",
        Figure(2.0, "published", "Anthropic API, $ per million input tokens"),
        Figure(10.0, "published", "Anthropic API, $ per million output tokens"),
    ),
    (
        "Claude Haiku 5.5",
        Figure(0.10, "published", "Anthropic API, $ per million input tokens (prompts under 100k)"),
        Figure(0.50, "published", "Anthropic API, $ per million output tokens"),
    ),
)


@dataclass(frozen=True)
class Cost:
    seconds: float  # wall-clock
    usd: float  # everything: compute, retries, storage, requests, egress, transcription

    @property
    def floor(self) -> float:
        return price_floor(self.usd)


def _check(minutes: float, coverage: float) -> None:
    if minutes < 0:
        raise ValueError("minutes must be >= 0")
    if not 0.0 <= coverage <= 1.0:
        raise ValueError("mascot coverage must be between 0 and 1")


def program_of(minutes: float, program_minutes: float | None) -> float:
    return program_minutes if program_minutes is not None else minutes * PROGRAM_RATIO.value


def _storage(in_gb: float, out_gb: float) -> float:
    parts = math.ceil(in_gb * 1000.0 / PART_MB) + math.ceil(out_gb * 1000.0 / PART_MB)
    storage = R2_USD_PER_GB_MONTH.value * (in_gb * INPUT_DAYS / 30.0 + out_gb * OUTPUT_DAYS / 30.0)
    requests = (parts + 4) * R2_CLASS_A_USD.value + (2 * parts + 4) * R2_CLASS_B_USD.value
    return storage + requests + (in_gb + 2 * out_gb) * EGRESS_USD_PER_GB.value


def mac(minutes: float, style: Style, coverage: float = 1.0, program_minutes: float | None = None) -> Cost:
    """Everything on this Mac. Costs nothing; time is what matters."""
    _check(minutes, coverage)
    program = program_of(minutes, program_minutes)
    seconds = (
        minutes * 60.0 / MAC_TRANSCRIBE_X.value
        + minutes * MAC_OCR_S_PER_MIN.value
        + program * MAC_RENDER_S_PER_PROGRAM_MIN.value
    )
    if style == "lipsync":
        seconds += minutes * MAC_LIPSYNC_S_PER_MIN.value
    else:
        seconds += program * 60.0 * MASCOT_FPS.value * coverage / MAC_FACECOPY_FPS.value
    return Cost(seconds, 0.0)


def gpu_facecopy(
    minutes: float,
    gpu: GpuOffer,
    coverage: float = 1.0,
    program_minutes: float | None = None,
    hosted: bool = False,
) -> Cost:
    """Face-copy animation on a rented GPU, mascot only. `hosted=False`: driving clips come from the Mac."""
    _check(minutes, coverage)
    program = program_of(minutes, program_minutes)
    work = program * 60.0 * MASCOT_FPS.value * coverage / gpu.fps.value
    start = gpu.cold_start_s.value + MODEL_LOAD_S.value
    compute = max(start + work, gpu.min_billed_s) * gpu.usd_per_s.value
    transfer = 0.0 if hosted else _storage(DRIVING_MB_PER_MIN.value * program / 1000.0, 0.003 * program)
    return Cost(start + work, compute * (1 + RETRY_RATE.value) + transfer)


def hosted(
    minutes: float,
    cpu: CpuOffer,
    style: Style = "lipsync",
    gpu: GpuOffer | None = None,
    coverage: float = 1.0,
    program_minutes: float | None = None,
    upload_mb: float | None = None,
) -> Cost:
    """A hosted service: the customer uploads the recording and every step runs remotely.

    CPU machine: privacy scan, lip-sync (default style) and render. Workers AI: transcript.
    face-copy adds the GPU animation (mascot only) and drops the lip-sync step.
    """
    _check(minutes, coverage)
    if style == "face-copy" and gpu is None:
        raise ValueError("face-copy needs a GPU option")
    program = program_of(minutes, program_minutes)
    work = minutes * OCR_S_PER_MIN.value + program * RENDER_S_PER_PROGRAM_MIN.value
    if style == "lipsync":
        work += minutes * LIPSYNC_S_PER_MIN.value
    cpu_s = work / cpu.speed
    start = cpu.cold_start_s.value
    compute = max(start + cpu_s, cpu.min_billed_s) * cpu.usd_per_s.value
    transcribe_usd = minutes * TRANSCRIBE_USD_PER_MIN.value
    transcribe_s = minutes * 60.0 / TRANSCRIBE_X_HOSTED.value
    in_gb = (upload_mb if upload_mb is not None else UPLOAD_MB_PER_MIN.value * minutes) / 1000.0
    usd = (
        compute * (1 + RETRY_RATE.value)
        + transcribe_usd
        + _storage(in_gb, OUTPUT_MB_PER_MIN.value * program / 1000.0)
    )
    seconds = transcribe_s + start + cpu_s
    if style == "face-copy" and gpu is not None:
        anim = gpu_facecopy(minutes, gpu, coverage, program_minutes, hosted=True)
        usd += anim.usd
        seconds += anim.seconds  # the render waits for the animation
    return Cost(seconds, usd)


def price_floor(cost_usd: float) -> float:
    """Lowest per-video price covering cost x margin after card fees, rounded up to the cent."""
    fixed_share = CARD_FEE_FIXED_USD.value / VIDEOS_PER_CHARGE.value
    gross = (cost_usd * TARGET_MARGIN.value + fixed_share) / (1.0 - CARD_FEE_PCT.value)
    return max(MIN_PRICE_USD, math.ceil(round(gross * 100.0, 6)) / 100.0)


def planner_tokens(
    minutes: float, request_chars: int | None = None, frames: int | None = None
) -> tuple[int, int]:
    """(input, output) tokens of one plan call: the request text, its frames and the answer."""
    text = (
        request_chars / 4.0
        if request_chars is not None
        else PLAN_TEXT_TOKENS_FIXED.value + minutes * PLAN_TEXT_TOKENS_PER_MIN.value
    )
    n = PLAN_FRAMES.value if frames is None else frames
    return int(text + n * IMAGE_TOKENS.value), int(PLAN_OUTPUT_TOKENS.value)


def planner_api(
    minutes: float, model: str, request_chars: int | None = None, frames: int | None = None
) -> float:
    """$ for one plan call on the API (`--planner api`, not built). One call, no retries counted."""
    tin, tout = planner_tokens(minutes, request_chars, frames)
    for name, pin, pout in PLAN_MODELS:
        if name == model:
            return (tin * pin.value + tout * pout.value) / 1e6
    raise KeyError(f"unknown model {model!r}")


def cpu_by_key(key: str) -> CpuOffer:
    for o in CPU_OFFERS:
        if o.key == key:
            return o
    raise KeyError(f"unknown CPU option {key!r}; known: {', '.join(o.key for o in CPU_OFFERS)}")


def gpu_by_key(key: str) -> GpuOffer:
    for o in GPU_OFFERS:
        if o.key == key:
            return o
    raise KeyError(f"unknown GPU option {key!r}; known: {', '.join(o.key for o in GPU_OFFERS)}")


def all_figures() -> list[Figure]:
    found = [v for v in globals().values() if isinstance(v, Figure)]
    for o in CPU_OFFERS:
        found += [o.usd_per_s, o.cold_start_s]
    for g in GPU_OFFERS:
        found += [g.usd_per_s, g.fps, g.cold_start_s]
    for _name, pin, pout in PLAN_MODELS:
        found += [pin, pout]
    return found


# --- Text for `studio estimate` -----------------------------------------------------------------


def duration_text(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    mins, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{mins:02d}m"
    if mins:
        return f"{mins}m{secs:02d}s"
    return f"{secs}s"


def _table(rows: list[tuple[str, ...]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  " + "  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    lines.insert(1, "  " + "  ".join("-" * w for w in widths))
    return "\n".join(lines)


def tables(
    minutes: float,
    coverage: float = 1.0,
    program_minutes: float | None = None,
    upload_mb: float | None = None,
) -> str:
    lip, face = (
        mac(minutes, "lipsync", coverage, program_minutes),
        mac(minutes, "face-copy", coverage, program_minutes),
    )
    out = [
        "On this Mac (no cost):",
        f"  lip-sync mascot (default)  ~{duration_text(lip.seconds)}",
        f"  face-copy mascot           ~{duration_text(face.seconds)}",
        "",
        "Face-copy on a rented GPU (--runner remote; only short driving clips leave this Mac):",
        _table(
            [("GPU", "Animation time", "Cost")]
            + [
                (g.label, duration_text(c.seconds), f"${c.usd:.2f}")
                for g in GPU_OFFERS
                for c in [gpu_facecopy(minutes, g, coverage, program_minutes)]
            ]
        ),
        "",
        "Hosted service (customer uploads, every step remote) - cost and lowest price covering 3x cost:",
    ]
    cheapest_gpu = min(GPU_OFFERS, key=lambda g: gpu_facecopy(minutes, g, coverage, program_minutes).usd)
    rows: list[tuple[str, ...]] = [
        ("CPU machine", "Time", "Lip-sync cost", "Floor", "+ face-copy cost", "Floor")
    ]
    for cpu in CPU_OFFERS:
        a = hosted(minutes, cpu, "lipsync", None, coverage, program_minutes, upload_mb)
        b = hosted(minutes, cpu, "face-copy", cheapest_gpu, coverage, program_minutes, upload_mb)
        rows.append(
            (
                cpu.label,
                duration_text(a.seconds),
                f"${a.usd:.2f}",
                f"${a.floor:.2f}",
                f"${b.usd:.2f}",
                f"${b.floor:.2f}",
            )
        )
    out.append(_table(rows))
    out.append(f"  (face-copy priced on the cheapest GPU here: {cheapest_gpu.label})")
    out += ["", planner_text(minutes)]
    return "\n".join(out)


def planner_text(minutes: float, request_chars: int | None = None, frames: int | None = None) -> str:
    tin, tout = planner_tokens(minutes, request_chars, frames)
    rows: list[tuple[str, ...]] = [("Model", "Per video")]
    rows += [
        (name, f"${planner_api(minutes, name, request_chars, frames):.2f}") for name, _i, _o in PLAN_MODELS
    ]
    return "\n".join(
        [
            "Planning the edit (cuts, chapters, clips, titles):",
            "  the agent running studio, on the owner's own subscription (default)  $0 extra",
            f"  --planner api, a model called per video (not built; ~{tin // 1000}k tokens in, ~{tout // 1000}k out):",
            _table(rows),
        ]
    )


def planner_report(target: Path) -> str:
    """The API planner's cost for one work folder, from its real plan request when there is one."""
    rec = describe(target)
    req = target / "plan" / "request" / "request.md"
    frames_doc = target / "look" / "frames.json"
    chars = len(req.read_text()) if req.exists() else None
    frames = None
    if frames_doc.exists():
        import json

        frames = len(json.loads(frames_doc.read_text()).get("frames", []))
    basis = "from its plan request" if chars is not None else "estimated from its length"
    return f"Recording: {rec.minutes:.1f} min ({basis})\n\n{planner_text(rec.minutes, chars, frames)}"


@dataclass(frozen=True)
class Recording:
    minutes: float
    program_minutes: float | None
    mascot_coverage: float | None
    upload_mb: float | None


def describe(target: Path) -> Recording:
    """Length, cut length, mascot coverage and size of a work folder, Cap recording or video file."""
    from . import media
    from .workdir import Work, read_json

    files: list[Path] = []
    program = coverage = None
    if (target / "source.json").exists():
        w = Work(target)
        src = w.source
        minutes = float(src["duration"]) / 60.0
        files = [Path(src[k]) for k in ("screen", "camera", "mic") if src.get(k)]
        tl_path = w / "cut" / "timeline.json"
        if tl_path.exists():
            from .steps.mascot import _enabled_parts, plan_chunks

            tl = read_json(tl_path)
            program = float(tl["duration"]) / 60.0
            if program > 0:
                shown = sum(c["dur"] for c in plan_chunks(tl, 20.0, _enabled_parts(w)))
                coverage = min(1.0, shown / (program * 60.0))
    elif (target / "recording-meta.json").exists():
        from .steps.prep import describe_cap

        src = describe_cap(target)
        minutes = float(src["duration"]) / 60.0
        files = [Path(src[k]) for k in ("screen", "camera", "mic") if src.get(k)]
    elif target.is_file():
        minutes = media.duration(target) / 60.0
        files = [target]
    else:
        raise SystemExit(f"{target}: not a work folder, a Cap recording or a video file")
    size = sum(p.stat().st_size for p in files if p.exists()) / 1e6 if files else None
    return Recording(minutes, program, coverage, size)


def report(target: Path, coverage: float | None = None) -> str:
    rec = describe(target)
    cov = (
        coverage
        if coverage is not None
        else (rec.mascot_coverage if rec.mascot_coverage is not None else 1.0)
    )
    program = program_of(rec.minutes, rec.program_minutes)
    cut = "measured cut" if rec.program_minutes is not None else f"cut assumed at {PROGRAM_RATIO.value:.0%}"
    head = (
        f"Recording: {rec.minutes:.1f} min ({cut}: {program:.1f} min), mascot on screen {cov:.0%} of the cut"
        + (f", {rec.upload_mb / 1000:.1f} GB" if rec.upload_mb else "")
    )
    foot = (
        "Estimates only: nothing was contacted or started. Prices checked December 2026; each speed is\n"
        "measured, published or estimated (studio/estimate.py, docs/cloud.md)."
    )
    return f"{head}\n\n{tables(rec.minutes, cov, rec.program_minutes, rec.upload_mb)}\n\n{foot}"
