# Running studio in the cloud

Status: options, cost model and design, December 2026. Nothing has been rented, deployed or signed up for. Turning on any paid option is the owner's decision.

The goal: compute that exists only while a video is processing, billed per second, so each video, and later each paying customer, covers its own cost. `studio estimate <recording>` prints the time and cost of a video before it runs (see the end of this document).

Every number below is labelled **measured** (timed on a real run), **published** (from the provider's or project's own page, or studio's own setting) or **estimated** (an assumption, to be replaced with a measurement). Prices were checked in December 2026, and some sources disagree. Confirm on the live pricing page before turning anything on. The numbers live in one place, `studio/estimate.py`, and the tables here were generated from it.

## The short version

- **The default mascot needs no GPU.** It is audio-driven 2D lip-sync: Rhubarb Lip Sync times mouth shapes from the audio and ffmpeg composites them, all on the CPU. Measured on a 24.9-minute recording: the lip-sync mascot took 11 minutes (659 s, about 51 CPU-minutes), and the whole video took **about 21 minutes end to end on the Mac, at $0**.
- **For the owner's own videos, no cloud is needed.** Keep running locally.
- **For a hosted service, the default path costs about a cent a minute on a CPU container** ($0.31 for a 25-minute video on Cloudflare Containers, $0.13 on Modal CPU). The price floor is the $1 minimum up to about 20–25 minutes of video.
- **Planning the edit costs nothing extra locally**: the agent running studio writes the plan on the owner's own subscription (`studio plan`, see `docs/planning.md`). A hosted service calling a model per video (`--planner api`, not built) would add about $0.58 a video on Claude Opus 5.5 or $0.29 on Claude Sonnet 5.5 (25 minutes, ~45k tokens in, ~20k out).
- **GPU becomes an optional premium mode, "face-copy"** (LivePortrait copies the speaker's face onto the mascot). On the Mac it renders at 1.8 fps, about 8 minutes of compute per minute of mascot (measured: ~3 h for a 25-minute recording), and drains the battery. On a rented GPU it is $0.26–0.57 a video and 13–30 minutes.

## What each step needs

| Step | On the Mac (36 GB Apple silicon) | Needs a GPU? |
| --- | --- | --- |
| Transcript (Whisper) | 50.6 s for 24.9 min (measured, mlx_whisper) | No. On CPU, or Workers AI at $0.0005/audio-minute (published) |
| Privacy scan (OCR on sampled frames) | 334 s for 24.9 min (measured, Apple Vision) | No |
| Mascot, **lip-sync** (default) | 659 s for 24.9 min (measured: Rhubarb, 6 pieces at a time, ~3,030 CPU-s) | **No** |
| Mascot, **face-copy** (premium) | 1.8 fps, median 167 s per 20 s chunk at 15 fps (measured); ~3 h for 25 min | Yes, to be practical |
| Cut, captions, clips, thumbnails (encodes) | 229 s for a 19.6-min cut (measured: render 170 s, clips 59 s, VideoToolbox) | No; software x264 on a CPU box |
| Edit plan (`studio plan`) | 19 s for 48 frames and their OCR, then the agent's own time | No; the model runs in the agent the owner already pays for |

Three places a video can be made:

- **This Mac** (`--runner local`, the default): everything local, $0.
- **This Mac plus a rented GPU for face-copy** (`--runner remote`): only the face-copy animation goes remote. It sends 360p driving clips of the kept seconds and the mascot image, a few MB a minute, and gets the animated chunks back. **The screen recording never leaves the Mac.**
- **Hosted service** (design only): a customer uploads the recording and every step runs on rented machines. This is the case that needs a price.

## The compute-cost model

For a recording of **L** minutes, with a cut (program) of **P** minutes (P ≈ 0.79 L, measured) and the mascot on screen for a share **c** of the cut:

```
CPU seconds   = L × (OCR + lip-sync cue s/min) + P × render s/min, ÷ machine speed   [reference: 4 vCPU]
transcript $  = L × $0.0005 (Workers AI Whisper)
CPU $         = max(cold start + CPU seconds, billing minimum) × machine $/s

face-copy GPU seconds = cold start + model load + P × 60 × 15 fps × c ÷ LivePortrait fps on that GPU
face-copy $           = max(GPU seconds, billing minimum) × GPU $/s           [replaces the lip-sync step]

cost $        = (CPU $ + GPU $) × (1 + retry rate) + transcript $ + storage $ + request $ + egress $
price floor   = (cost $ × 3 + card fixed fee ÷ videos per charge) ÷ (1 − card % fee), at least $1
```

### Per-step speeds

| Input | Value | Basis | Source or reasoning |
| --- | --- | --- | --- |
| Cut length ÷ recording length | 0.79 | measured | One 24.9-minute recording cut to 19.6 minutes |
| Privacy-scan OCR | 18 s per video-minute on 4 vCPU | estimated | ~1.2 sampled frames per second of video, ~4 frames/s of OCR (Tesseract-class) on 4 vCPU. The Mac's Vision OCR measured 13.4 s/min. |
| Lip-sync cues | 30 s per video-minute on 4 vCPU | estimated from a measurement | Rhubarb used 122 CPU-s per video-minute, one thread per piece (measured on the Mac under Rosetta), split across 4 vCPU. On the Mac, 26.9 s per minute (measured). |
| Render (cut, captions, clips, thumbnails) | 60 s per cut-minute on 4 vCPU | estimated | Software x264 at 1080p runs at about real time on 4 vCPU; the mascot overlay is a cheap ffmpeg composite |
| Transcript, hosted | $0.0005 per audio-minute, ~30× real time | published price, estimated speed | Cloudflare Workers AI whisper-large-v3-turbo, chunks in parallel. A CPU alternative: faster-whisper small int8 transcribed ~13 min of audio in 102 s on 8 threads (51 s batched), published in its README. |
| Mascot frame rate | 15 fps | published | studio's own setting |
| Face-copy, model only | 12.8 ms per frame on an RTX 4090 (78 fps) | published | LivePortrait paper (arXiv 2407.03168) |
| Face-copy, end to end | 25 fps on a 4090, 14 on an A10, 11 on an L4 | estimated | About 1/3 of model-only once decode, crop, paste-back and encode count, scaled by fp16 throughput |
| Face-copy on the Mac | 1.8 fps | measured | MPS, median 167 s per 300-frame chunk |
| Cold start | 5 s CPU container, 15 s Modal GPU, 30 s RunPod, 60–180 s VM | estimated | From cached images; providers claim ~1 s warm |
| Face-copy model load | 20 s per job | estimated | Weights on a cached volume |
| Retries | 10% of jobs rerun once in full | estimated | |

### Prices used

| Option | $/hour while running | What it is | Basis |
| --- | --- | --- | --- |
| Cloudflare Containers standard-4 | $0.40 (4 vCPU at $0.000020/vCPU-s, 12 GiB at $0.0000025/GiB-s, 20 GB disk) | Per-second containers on the existing Cloudflare account. CPU is billed on active use, so this is an upper bound. Workers Paid ($5/month) includes 375 vCPU-minutes and 25 GiB-hours a month. | published |
| Modal CPU, 8 vCPU / 16 GiB | $0.32 ($0.0000131/core-s, 1 core = 2 vCPU; $0.00000222/GiB-s) | Per-second serverless functions, scale to zero | published |
| Hetzner CCX33, 8 vCPU | $0.22, at least a full hour per job | A VM started per job and deleted after | published (third-party tracker; prices rose June 2026) |
| Modal L4 / A10 (face-copy) | $0.80 / $1.10, +$0.32 for CPU and RAM | Serverless GPU | published |
| RunPod Serverless 24 GB / RTX 4090, flex (face-copy) | $0.68 / $1.12 | Serverless GPU, scale to zero after 5 s idle | published |
| AWS g6.xlarge L4 (face-copy) | $0.80, 60 s minimum | On-demand VM | published |
| This Mac | $0 | Already owned | |

### Time and cost per video

Time is wall-clock, start to finish. Cost covers compute, retries, transcription, storage, requests and egress. The floor is the lowest price that covers 3× cost after card fees, never below $1.

**On this Mac** ($0):

| Mascot | 10 min | 25 min | 60 min |
| --- | --- | --- | --- |
| Lip-sync (default) | 8m36s | 21m29s | 51m35s |
| Face-copy | 1h09m | 2h54m | 6h59m |

**Face-copy on a rented GPU** (`--runner remote`, the rest stays on the Mac): animation time / cost

| GPU | 10 min | 25 min | 60 min |
| --- | --- | --- | --- |
| Modal L4 | 11m21s / $0.23 | 27m31s / $0.56 | 1h05m / $1.33 |
| Modal A10 | 9m03s / $0.24 | 21m45s / $0.57 | 51m22s / $1.34 |
| RunPod Serverless 24 GB (flex) | 11m36s / $0.15 | 27m46s / $0.35 | 1h05m / $0.82 |
| RunPod Serverless RTX 4090 (flex) | 5m34s / $0.11 | 12m41s / $0.26 | 29m16s / $0.60 |
| AWS g6.xlarge L4 VM | 14m06s / $0.21 | 30m16s / $0.45 | 1h07m / $1.00 |

**Hosted service, lip-sync (default)**: time / cost / floor

| CPU machine | 10 min | 25 min | 60 min |
| --- | --- | --- | --- |
| Cloudflare Containers standard-4 | 16m19s / $0.12 / $1.00 | 40m40s / $0.31 / $1.02 | 1h37m / $0.74 / $2.36 |
| Modal CPU (8 vCPU, 16 GiB) | 8m22s / $0.05 / $1.00 | 20m48s / $0.13 / $1.00 | 49m47s / $0.32 / $1.04 |
| Hetzner CCX33 VM (8 vCPU), hourly | 9m17s / $0.25 / $1.00 | 21m42s / $0.26 / $1.00 | 50m42s / $0.28 / $1.00 |

**Hosted service, face-copy premium** (CPU steps as above, plus the animation on a RunPod RTX 4090): time / cost / floor

| CPU machine | 10 min | 25 min | 60 min |
| --- | --- | --- | --- |
| Cloudflare Containers standard-4 | 16m53s / $0.20 / $1.00 | 40m51s / $0.48 / $1.54 | 1h36m / $1.12 / $3.53 |
| Modal CPU (8 vCPU, 16 GiB) | 11m26s / $0.15 / $1.00 | 27m14s / $0.36 / $1.16 | 1h04m / $0.83 / $2.63 |
| Hetzner CCX33 VM (8 vCPU), hourly | 12m21s / $0.37 / $1.20 | 28m08s / $0.52 / $1.68 | 1h04m / $0.88 / $2.80 |

A worked example: 25 minutes, hosted, lip-sync, on Cloudflare Containers.
- Start-up: 5 s.
- Transcript (Workers AI): $0.013.
- Privacy scan: 450 s ($0.050).
- Lip-sync cues: 750 s ($0.084).
- Render: 1,185 s ($0.132).
- Retries: +$0.027. Storage and requests: $0.004. Egress: $0.
- **Total about $0.31 ($0.012 a minute). The floor is $1.02.**

What this shows:
- **Rendering is the biggest cost** on the default path, with the lip-sync cues second. Faster encode settings, or rendering clips at lower resolution, move the total more than anything else.
- **Per-second billing beats hourly for short jobs.** Hetzner's hourly VM is the cheapest per hour but bills a full hour per job: it costs about the same as Cloudflare at 25 minutes, less from about half an hour on, and only overtakes Modal CPU past about 75 minutes.
- **Face-copy roughly doubles the cost** and adds 5–28 minutes (10- to 60-minute videos), even on the fastest GPU.

### Costs other than compute, per video

| Item | Rate | Basis | Per 25-min video |
| --- | --- | --- | --- |
| Storage (R2), hosted | $0.015/GB-month; uploads ~120 MB/min kept 1 day, outputs ~30 MB/min kept 7 days | published rate, estimated sizes | ~$0.004 |
| Requests (R2) | $4.50/M writes, $0.36/M reads; 100 MB multipart parts | published | ~$0.0002 |
| Egress | R2 has no egress fees; providers don't charge for ingress | published | $0 |
| Transcript (Workers AI) | $0.0005 per audio-minute | published | $0.013 |
| Failed and retried jobs | 10% rerun once in full | estimated | +10% of compute |
| Card fees (when charging) | 2.9% + $0.30 per charge; credits sold in bundles of ~5 videos | published rate, estimated bundle | in the price floor |

Storage and transfer are rounding errors. Card fees are the largest cost after compute: the $0.30 fixed fee alone is more than the compute of a short video, which is why credits should be sold in bundles.

### Suggested price floor

- **Lip-sync (default):** cost about $0.012 per video-minute on Cloudflare, $0.005 on Modal CPU. The floor is $1 per video up to ~25 minutes, then about $0.04 a minute.
- **Face-copy (premium):** cost about $0.015–0.02 per video-minute. The floor is about $0.06 a minute (25 min: $1.54 on Cloudflare plus RunPod).
- **A simple public price that clears every option here: lip-sync at $1 per video up to 20 minutes, then $0.04 a minute; face-copy at $0.15 a minute with a $2 minimum.** A model planning each edit on the API would add its cost on top (about $0.29–0.58 a video, above).
- This is a floor for covering costs, not a pricing decision. What to charge is a business question for the owner, with Sales and GTM.

## Options: open source first, then build, then paid

### 1. Open source and self-hosted (no provider)

- **The Mac.** It costs $0, and with lip-sync a 25-minute video takes ~21 minutes. For the owner's own videos this is the answer. Face-copy still runs here too, overnight, at ~3 h.
- **Every default step is open source and CPU-only:** Rhubarb Lip Sync (MIT), ffmpeg (LGPL/GPL; running it on our own servers is not distribution), Whisper and faster-whisper (MIT), Tesseract (Apache 2.0) for OCR off the Mac. Nothing in the default path needs a model provider.
- **Open-source orchestration ([SkyPilot](https://github.com/skypilot-org/skypilot), [dstack](https://github.com/dstackai/dstack)).** These start jobs on whichever cloud is cheapest and stop them after. They are free software but still need a provider account, so they reduce lock-in, not cost. Worth it only once we use more than one provider.
- Our runner (`studio/remote/server.py`) is open code with no provider in it. Any machine can run it.

### 2. Build our own

- **A small always-on CPU box** (a mini PC, ~$300–600 once, estimated) could run the hosted service's default path for many customers: lip-sync needs no GPU. But a box at home or a monthly dedicated server is a flat cost whether there is one video or a hundred. That is the opposite of "each customer covers their own compute", and it brings upkeep (OS, uptime, network). **Not worth it until a service keeps it busy most of the day.**
- **A used RTX 3090 or 4090 desktop for face-copy**: ~$1,200–2,500 once (estimated). Against ~$3.40–7.30 a month of serverless GPU at the owner's volume, it would take decades to pay back.
- Either becomes interesting only at steady volume. Then an owned or reserved machine is the cheapest per minute, with serverless covering the peaks. Same runner, different URL.

### 3. Paid, on demand, per second

**CPU (the default path):**

| Provider | Model | Cold start | Upkeep | Terms and data |
| --- | --- | --- | --- | --- |
| **Cloudflare Containers** | Per-second containers started from a Worker, scale to zero. Needs Workers Paid ($5/month), which includes some CPU each month. | Seconds | Low: a Dockerfile and a Worker binding, deployed with `wrangler`, on the account that already runs R2, D1 and Workers AI | One vendor and one DPA for storage, compute and transcription. Data never leaves Cloudflare between steps. |
| **Modal CPU** | Per-second functions, scale to zero. Starter plan includes $30 of compute a month (published). | Seconds | Lowest code: a Python file in this repo | SOC 2 Type II |
| **Hetzner Cloud** | VMs billed by the hour | ~1 minute | Medium: start, watch and delete VMs ourselves | EU (GDPR) data centres; a full hour billed per job |

**GPU (face-copy premium only):**

| Provider | Model | Cold start | Upkeep | Terms and data |
| --- | --- | --- | --- | --- |
| **Modal** | Serverless GPU per second, scale to zero; the same $30 monthly credit | Seconds plus model load | Lowest: `studio/remote/modal_app.py`, deployed with one command, no image registry | SOC 2 Type II. Inputs sit on a volume only while a job runs, and the runner deletes them. |
| **RunPod Serverless** | Per second, flex workers scale to zero after 5 s idle | ~1 s warm, longer cold | Medium: we build and push a Docker image | Use **Secure Cloud** only. Community Cloud runs on third-party hosts. |
| **AWS (g6, L4)** | On-demand VM, per second after the first minute | Minutes | Highest: IAM, quotas, shutdown on idle | Strongest data terms. Overkill now. |
| **Vast.ai** | Marketplace, per hour | Minutes | Medium | **Not for face video**: hosts are mostly individuals. |
| **Hosted LivePortrait (Replicate, fal)** | Per run | Seconds to minutes | None, but we don't control the model, the detector or retention | Community builds use InsightFace, which is non-commercial |
| **Cloudflare** | Containers have no GPUs yet | — | — | — |

**Terms-of-service points that hold for every option:**
- Face video is biometric-adjacent personal data. Pick processors with SOC 2 and a data processing addendum, delete after every job (built into the runner), and never use marketplace hosts for it. Lip-sync needs only the audio and a mascot image, so the default path sends no face video at all.
- **LivePortrait's code and weights are MIT, but its default face detector (InsightFace) is licensed for non-commercial research only.** Before charging anyone for face-copy, swap the detector for MediaPipe, which LivePortrait forks already support.
- Customer mascots made from other real people's faces are a likeness and deepfake risk. See the mascot library below.

## Recommendation

**For the owner now: keep everything on the Mac. $0 a month, nothing to turn on.**
- With lip-sync, a 25-minute video takes ~21 minutes locally. No cloud option is faster by enough to matter.
- **Face-copy, when wanted:** Modal, L4, `--runner remote`. At a few videos a week (~13 a month at 25 minutes), about **$7 a month of compute, inside Modal Starter's $30 of free monthly credit, so $0 billed.** RunPod's 4090 would be ~$3.40 a month and twice as fast, but needs a Docker image; benchmark it before a paid launch.

**For a hosted service later: Cloudflare Containers for the CPU steps, Workers AI for transcripts, R2 for files.**
- $0.31 for a 25-minute video. At the owner's volume, ~$4 a month on top of Workers Paid's $5.
- Modal CPU is about half the price per video on these estimates, but the difference is cents, and Cloudflare keeps storage, queue, compute and transcription on one account, one bill and one data processor that already runs the owner's other services.
- Face-copy as a premium add-on through Modal (or RunPod after a benchmark), dispatched by the same queue.

**What turning on face-copy remote takes, all of it the owner's decision:**
1. Create a Modal account on the Starter plan. If Modal asks for a card, set a workspace spending limit at the free credit.
2. `modal token new`.
3. `modal secret create studio-remote STUDIO_REMOTE_TOKEN=<random>`.
4. `modal deploy studio/remote/modal_app.py`.
5. Store the endpoint URL and token in the OS keychain (`studio-remote-url`, `studio-remote-token`: the macOS Keychain, or the Secret Service on Linux via `secret-tool store --label=... service <name>`), or set `STUDIO_REMOTE_URL` and `STUDIO_REMOTE_TOKEN`.
6. Run `studio make --runner remote`.

## The remote runner (`--runner local|remote`)

- `--runner local` (the default) changes nothing.
- `--runner remote` sends only the face-copy animation (`REMOTE_STEPS = {"liveportrait"}`) to the worker and runs every other step locally. The lip-sync mascot always runs locally; it is faster than an upload.
- With no endpoint configured, it stops before any work and names what's missing.

The client speaks one small HTTP protocol, so the same client works with Modal, RunPod, our own box, or the future service:

```
POST   /v1/jobs                       {step, params, inputs:[{path, sha256, size}], outputs:[path]} → 201 {id}
PUT    /v1/jobs/{id}/inputs/{path}    raw bytes (server checks sha256 and size)
POST   /v1/jobs/{id}/start            → 202
GET    /v1/jobs/{id}                  → {status: created|queued|running|done|failed, outputs?, error?}
GET    /v1/jobs/{id}/outputs/{path}   raw bytes (client checks sha256); only outputs declared at creation
DELETE /v1/jobs/{id}                  stops the job if it is running and deletes every input and output;
                                      always called, also on failure
```

- Auth is `Authorization: Bearer <token>`. The endpoint and token come from `STUDIO_REMOTE_URL` and `STUDIO_REMOTE_TOKEN`, or the OS keychain (macOS Keychain, Linux Secret Service), never from files in the repo. Plain `http://` is refused except to this machine.
- Files stream in 1 MB chunks and are checksummed both ways. Paths are relative, plain segments only, so neither side can write outside its job folder.
- A failed, timed-out or interrupted run sends DELETE. The server removes the job and stops the work: it cancels the provider's call (Modal), and the step checks for the delete every few seconds and kills LivePortrait. Whatever the step writes after the delete is removed when it ends, however it ends.
- On a shared volume (Modal) the worker sees the delete only once it can reload the volume, so on Modal the reliable parts are the cancelled call and the check when the step ends. The backstop everywhere is the sweep: any job older than a day is removed every hour (a timer in `serve()`, a schedule in the Modal app), by the creation time recorded in the job, for a client that never got to send DELETE.
- The step then simply reruns, skipping chunks already finished locally.
- `studio/remote/server.py` is the reference server. It keeps its state on disk, so a web front and a GPU worker can share a volume. The tests run the real client against it over HTTP with a fake LivePortrait step. `studio/remote/modal_app.py` wraps the same store for Modal and is not deployed.

## The multi-user service (design only)

Whether this becomes a business is a separate decision. This section only keeps that door open.

```
CLI / web ──► Cloudflare Worker (API, auth) ──► D1 (users, jobs, mascots, usage)
   │                 │
   │ presigned       ├──► Queue ──► Container (CPU: OCR, lip-sync, render) ◄──► Workers AI (Whisper)
   ▼ PUT/GET         │                    │
  R2 (inputs, outputs, mascots;           └──► face-copy only: serverless GPU (Modal / RunPod)
      encrypted per job)  ◄────────────────── presigned R2 GET/PUT + signed completion callback
```

**Upload and storage.**
- Clients upload straight to R2 with presigned multipart URLs. Video is too big for a Worker request body, and R2 has no egress fees.
- Each job gets a random 256-bit key. Objects are written with R2's SSE-C (customer-supplied keys), so R2 never stores the key.
- The key sits in D1, encrypted under a Worker secret, and goes to the container inside its signed request. Deleting the key shreds the data, even if a copy of an object lingers.

**Retention and deletion.**
- Inputs are deleted when the job ends, with an R2 lifecycle rule on `inputs/` (1 day) as a backstop.
- Outputs are kept 7 days.
- "Delete now" removes the objects and the key at once.
- Logs hold ids, sizes and timings, never content or file names. No training on customer data, stated in the terms.

**CLI-first privacy.** Customers using the CLI can make the default video entirely on their own machine and only buy face-copy, which sends driving clips, not the screen. Browser uploads get the privacy scan server-side before anything else runs.

**Job queue.**
- A D1 `jobs` table holds the state (uploaded → queued → running → done/failed → deleted), with Cloudflare Queues for dispatch.
- The queue consumer starts one container per job; it exists only for that job. Face-copy jobs also start a serverless GPU job with presigned URLs and a signed callback.
- Guards: per-customer concurrency (1–2), a global concurrency cap, and a **spend circuit breaker** that stops dispatching at a monthly compute-spend cap.
- `studio estimate`'s model gives the quote shown before upload.

**Per-customer mascot library.**
- A D1 `mascots` table: id, owner (null for stock), name, R2 key, mouth-shape set, consent flag, status (pending review / active).
- Stock mascots are shared, and uploaded ones are private to their owner. A lip-sync mascot is a set of mouth-shape images; a face-copy mascot also caches LivePortrait's appearance features on upload.
- Uploads must be characters the customer owns, or their own face. Photoreal faces of other people are refused or held for review.

**Auth.**
- Google or GitHub OAuth, or email magic links, in the Worker, with sessions in HttpOnly cookies.
- The CLI gets a per-customer API token: scoped, revocable, kept in the customer's keychain. The same protocol as `--runner remote`, with the service as the endpoint.

**Billing, later (design only).**
- From day one, every job records CPU- and GPU-seconds, machine type and the estimate it was quoted, in a `usage` table.
- When charging starts: prepaid credits through Stripe Checkout, with webhooks into a credits ledger. A job dispatches only if the estimate is covered, and the actual usage is settled after.

**Relation to the existing Cloudflare setup.**
- A new Worker with its own D1 database, R2 bucket and container image, in its own repository, on the same Cloudflare account and the same local `wrangler deploy` habit.
- It is separate from the agent back office. At most it reports runs through the back office's API, like any other product.

**What stays local-only, always.**
- For personal use: the screen recording, the final composite and encode, and the privacy scan with its review.
- YouTube and X credentials, and the upload kit.
- Original mascot artwork before any upload.
- Provider and service tokens (in the Keychain).

## `studio estimate <recording>`

It prints, for one recording and before anything runs: its real length, cut and size; the time on this Mac for lip-sync and face-copy; face-copy on each GPU; and the hosted cost and price floor on each CPU machine, with and without face-copy; and what planning the edit would cost on the API (`--planner api`, not built) next to $0 for the agent path. `--coverage` sets the share of the cut with the mascot on screen (by default, from the plan when there is one).

It only does arithmetic. It never contacts a provider. When real runs are measured, their numbers replace the estimated speeds in `studio/estimate.py`, labelled `measured`.
