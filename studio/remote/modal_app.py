"""The remote worker on Modal: the same protocol and JobStore, with the GPU only while a job runs.

NOT DEPLOYED. Deploying needs a Modal account, which is the owner's decision (see
docs/cloud.md). Nothing in studio imports this file; `modal` is not a dependency.

What it sets up, when deployed with `modal deploy studio/remote/modal_app.py`:

- `api`: a small CPU web endpoint that speaks the remote-runner protocol. It stays cheap and
  scales to zero between videos.
- `run_job`: the GPU function (an L4 by default) that runs one job's step and exits. It is
  billed per second, only while it runs.
- Two volumes: `studio-jobs` holds the jobs while they run (each deleted when the client
  deletes it; `sweep` runs every hour and removes any job older than a day); `studio-weights` holds LivePortrait's
  weights, so a cold start doesn't download them. Fill it once with
  `modal run studio/remote/modal_app.py::fetch_weights`.
- One secret, `studio-remote`, with `STUDIO_REMOTE_TOKEN`: the bearer token the Mac uses.
- `STUDIO_LIVEPORTRAIT_COMMIT` must be set to a LivePortrait commit when deploying, so the
  image is reproducible.

Then, on the Mac, store the endpoint URL and the token in the Keychain (items
`studio-remote-url` and `studio-remote-token`) and run `studio make --runner remote`.
"""

from __future__ import annotations

import os
from pathlib import Path

import modal

GPU = os.environ.get("STUDIO_MODAL_GPU", "L4")
JOBS = Path("/jobs")
WEIGHTS = Path("/weights")
LIVEPORTRAIT = Path("/opt/LivePortrait")
# A deploy must name the LivePortrait commit it builds, so the image is reproducible.
# Checked only where the app is deployed from: Modal imports this file again inside every
# container, where the variable isn't set and the image is already built.
LIVEPORTRAIT_COMMIT = os.environ.get("STUDIO_LIVEPORTRAIT_COMMIT", "")
if modal.is_local() and not LIVEPORTRAIT_COMMIT:
    raise SystemExit("set STUDIO_LIVEPORTRAIT_COMMIT to the LivePortrait commit to deploy")

app = modal.App("studio-remote")
jobs_volume = modal.Volume.from_name("studio-jobs", create_if_missing=True)
weights_volume = modal.Volume.from_name("studio-weights", create_if_missing=True)
token_secret = modal.Secret.from_name("studio-remote")

web_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("fastapi>=0.110")
    .add_local_python_source("studio")
)

gpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("git", "ffmpeg", "libgl1", "libglib2.0-0")
    .run_commands(
        f"git clone https://github.com/KwaiVGI/LivePortrait {LIVEPORTRAIT}",
        f"cd {LIVEPORTRAIT} && git checkout {LIVEPORTRAIT_COMMIT}",
        f"pip install -r {LIVEPORTRAIT}/requirements.txt 'huggingface_hub>=0.34,<2'",
        # LivePortrait reads its weights from pretrained_weights/ in its own folder.
        f"ln -s {WEIGHTS} {LIVEPORTRAIT}/pretrained_weights",
    )
    .env({"STUDIO_LIVEPORTRAIT_DIR": str(LIVEPORTRAIT), "STUDIO_LIVEPORTRAIT_PYTHON": "python"})
    .add_local_python_source("studio")
)


def _reload() -> None:
    """Reload the jobs volume, best effort: Modal refuses while this container has a file on it
    open (another request's download, say). The request then reads what this container last
    saw; the client polls again, and the delete and the sweep reload on their own."""
    try:
        jobs_volume.reload()
    except Exception:
        pass


def _store(launch=None):
    from studio.remote.server import JobStore
    from studio.remote.worker_steps import worker_steps

    return JobStore(
        JOBS,
        worker_steps(),
        launch=launch,
        sync_in=_reload,
        sync_out=jobs_volume.commit,
        cancel=lambda handle: modal.FunctionCall.from_id(handle).cancel(),
    )


@app.function(image=web_image, volumes={JOBS: jobs_volume}, schedule=modal.Period(hours=1), timeout=600)
def sweep() -> None:
    """Remove jobs older than a day, for clients that never sent DELETE. A few CPU-seconds an hour."""
    _store().sweep_now()


@app.function(image=gpu_image, volumes={WEIGHTS: weights_volume}, timeout=3600)
def fetch_weights() -> None:
    """Download LivePortrait's weights into the weights volume, once (LivePortrait's README)."""
    import subprocess

    subprocess.run(
        ["hf", "download", "KwaiVGI/LivePortrait", "--local-dir", str(WEIGHTS)]
        + ["--exclude", "*.git*", "README.md", "docs"],
        check=True,
    )
    weights_volume.commit()


@app.function(
    gpu=GPU, image=gpu_image, volumes={JOBS: jobs_volume, WEIGHTS: weights_volume}, timeout=6 * 3600
)
def run_job(job_id: str) -> None:
    _store().execute(job_id)


@app.function(image=web_image, volumes={JOBS: jobs_volume}, secrets=[token_secret], timeout=3600)
@modal.concurrent(max_inputs=20)
@modal.asgi_app()
def api():
    import hmac
    import json
    import tempfile

    from fastapi import FastAPI, HTTPException, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import FileResponse, JSONResponse

    from studio.remote.protocol import API_PREFIX, CHUNK
    from studio.remote.server import MAX_JSON_BYTES, ProtocolError

    token = os.environ["STUDIO_REMOTE_TOKEN"]
    store = _store(launch=lambda job_id: run_job.spawn(job_id).object_id)
    web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @web.middleware("http")
    async def auth(request: Request, call_next):
        header = request.headers.get("authorization", "")
        if not (header.startswith("Bearer ") and hmac.compare_digest(header[7:].encode(), token.encode())):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    @web.exception_handler(ProtocolError)
    async def protocol_error(request: Request, exc: ProtocolError):
        return JSONResponse({"error": exc.message}, status_code=int(exc.status))

    @web.post(API_PREFIX, status_code=201)
    async def create(request: Request):
        raw = await request.body()
        if len(raw) > MAX_JSON_BYTES:
            raise HTTPException(413)
        try:
            body = json.loads(raw or b"null")
        except json.JSONDecodeError:
            raise HTTPException(400, "invalid JSON") from None
        return await run_in_threadpool(store.create, body)

    @web.put(API_PREFIX + "/{job_id}/inputs/{rel:path}")
    async def put_input(job_id: str, rel: str, request: Request):
        try:
            length = int(request.headers.get("content-length", ""))
        except ValueError:
            raise HTTPException(411, "Content-Length required") from None
        if not 0 <= length <= store.max_input_bytes:
            raise HTTPException(413)
        # Refuse before reading the body: unknown job, unexpected path or wrong size.
        await run_in_threadpool(store.check_input, job_id, rel, length)
        with tempfile.TemporaryFile() as staged:
            written = 0
            async for chunk in request.stream():
                written += len(chunk)
                if written > length:
                    raise HTTPException(400, "upload larger than announced")
                staged.write(chunk)
            staged.seek(0)
            chunks = iter(lambda: staged.read(CHUNK), b"")
            await run_in_threadpool(store.receive_input, job_id, rel, chunks, length)
        return {"ok": True}

    @web.post(API_PREFIX + "/{job_id}/start", status_code=202)
    async def start(job_id: str):
        await run_in_threadpool(store.start, job_id)
        return {"ok": True}

    @web.get(API_PREFIX + "/{job_id}")
    async def status(job_id: str):
        return await run_in_threadpool(store.status, job_id)

    @web.get(API_PREFIX + "/{job_id}/outputs/{rel:path}")
    async def output(job_id: str, rel: str):
        path = await run_in_threadpool(store.output_path, job_id, rel)
        return FileResponse(path, media_type="application/octet-stream")

    @web.delete(API_PREFIX + "/{job_id}")
    async def delete(job_id: str):
        await run_in_threadpool(store.delete, job_id)
        return {"ok": True}

    return web
