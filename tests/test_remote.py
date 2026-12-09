"""The remote runner against a local mock worker: the real protocol over real HTTP, with a
fake mascot step standing in for LivePortrait. Synthetic bytes only."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from studio.remote.client import RemoteConfig, RemoteError, RemoteRunner
from studio.remote.server import JobStore, ProtocolError, serve

TOKEN = "test-token-not-a-secret"


def fake_liveportrait(
    params: Mapping[str, Any], work: Path, cancelled: Callable[[], bool] = lambda: False
) -> None:
    """Stands in for LivePortrait: reads its inputs from the work folder, writes its outputs there."""
    if params.get("fail"):
        raise RuntimeError("synthetic failure")
    if params.get("skip_output"):
        return
    face = (work / "camera" / "face.mp4").read_bytes()
    mascot = (work / "mascots" / "mascot.png").read_bytes()
    (work / "mascot").mkdir(exist_ok=True)
    (work / "mascot" / "mascot.mov").write_bytes(b"MASCOT:" + mascot + b"|" + face[::-1])
    (work / "mascot" / "meta.json").write_text(json.dumps({"fps": params.get("fps")}))


OUTPUTS = ("mascot/mascot.mov", "mascot/meta.json")


def outputs_in(folder: Path) -> dict[str, Path]:
    return {rel: folder / rel for rel in OUTPUTS}


@pytest.fixture
def worker(tmp_path: Path) -> Iterator[tuple[str, JobStore, Path]]:
    store = JobStore(tmp_path / "server", {"liveportrait": fake_liveportrait})
    server = serve(store, TOKEN)
    port = server.server_address[1]
    yield f"http://127.0.0.1:{port}", store, tmp_path / "server"
    server.shutdown()
    server.server_close()


@pytest.fixture
def inputs(tmp_path: Path) -> dict[str, Path]:
    face, mascot = tmp_path / "face.mp4", tmp_path / "mascot.png"
    face.write_bytes(bytes(range(256)) * 12_000)  # ~3 MB, so chunked streaming is exercised
    mascot.write_bytes(b"\x89PNG synthetic")
    return {"camera/face.mp4": face, "mascots/mascot.png": mascot}


def client(url: str, token: str = TOKEN) -> RemoteRunner:
    return RemoteRunner(RemoteConfig(url=url, token=token, poll_interval_s=0.01))


def test_round_trip_downloads_outputs_and_deletes_the_remote_copy(worker, inputs, tmp_path):
    url, _, server_root = worker
    out = tmp_path / "out"
    client(url).run("liveportrait", {"fps": 25}, inputs, outputs_in(out))
    face = inputs["camera/face.mp4"].read_bytes()
    assert (out / "mascot/mascot.mov").read_bytes() == b"MASCOT:\x89PNG synthetic|" + face[::-1]
    assert json.loads((out / "mascot/meta.json").read_text()) == {"fps": 25}
    assert [p.name for p in server_root.iterdir() if not p.name.startswith(".")] == []
    assert sorted(p.name for p in (out / "mascot").iterdir()) == ["mascot.mov", "meta.json"]


def test_a_failed_step_is_reported_and_the_remote_copy_still_deleted(worker, inputs, tmp_path):
    url, _, server_root = worker
    with pytest.raises(RemoteError, match="remote step failed: RuntimeError"):
        client(url).run("liveportrait", {"fail": True}, inputs, outputs_in(tmp_path / "out"))
    assert [p.name for p in server_root.iterdir() if not p.name.startswith(".")] == []


def test_a_wrong_token_is_refused(worker, inputs, tmp_path):
    url, _, _ = worker
    with pytest.raises(RemoteError, match="HTTP 401"):
        client(url, token="wrong").run("liveportrait", {}, inputs, outputs_in(tmp_path / "out"))


def test_only_allowlisted_steps_leave_the_machine(worker, inputs, tmp_path):
    url, _, server_root = worker
    with pytest.raises(RemoteError, match="always runs locally"):
        client(url).run("privacy-scan", {}, inputs, outputs_in(tmp_path / "out"))
    assert [p.name for p in server_root.iterdir() if not p.name.startswith(".")] == []


def test_a_step_that_skips_an_output_fails_and_leaves_nothing_behind(worker, inputs, tmp_path):
    url, _, server_root = worker
    out = tmp_path / "out"
    with pytest.raises(RemoteError, match="MissingOutputs"):
        client(url).run("liveportrait", {"skip_output": True}, inputs, outputs_in(out))
    assert not out.exists()
    assert [p.name for p in server_root.iterdir() if not p.name.startswith(".")] == []


def test_paths_must_stay_inside_the_work_folder(worker, inputs, tmp_path):
    url, _, _ = worker
    for bad in ("../escape.mp4", "/abs/face.mp4", "a//b", ""):
        with pytest.raises(RemoteError, match="relative path"):
            client(url).run(
                "liveportrait", {}, {bad: inputs["camera/face.mp4"]}, outputs_in(tmp_path / "out")
            )
    with pytest.raises(RemoteError, match="relative paths"):
        client(url).run("liveportrait", {}, inputs, {"../x": tmp_path / "x"})


def test_config_comes_from_the_environment_or_the_keychain():
    config = RemoteConfig.load(
        {"STUDIO_REMOTE_URL": "https://w.example", "STUDIO_REMOTE_TOKEN": "t"}, lambda s: None
    )
    assert (config.url, config.token) == ("https://w.example", "t")
    items = {"studio-remote-url": "https://k.example", "studio-remote-token": "k"}
    assert RemoteConfig.load({}, items.get).url == "https://k.example"


def test_plain_http_is_refused_for_anything_but_this_machine():
    with pytest.raises(RemoteError, match="plain http"):
        RemoteRunner(RemoteConfig(url="http://gpu.example.com", token=TOKEN))
    RemoteRunner(RemoteConfig(url="https://gpu.example.com", token=TOKEN))


def test_server_rejects_escaping_paths_and_bad_checksums(tmp_path):
    store = JobStore(tmp_path / "s", {"liveportrait": fake_liveportrait})
    out = ["mascot/mascot.mov"]
    with pytest.raises(ProtocolError):
        store.create(
            {
                "step": "liveportrait",
                "inputs": [{"path": "../x", "sha256": "0" * 64, "size": 1}],
                "outputs": out,
            }
        )
    with pytest.raises(ProtocolError):
        store.create(
            {
                "step": "liveportrait",
                "inputs": [{"path": "a", "sha256": "0" * 64, "size": 1}],
                "outputs": ["../o"],
            }
        )
    with pytest.raises(ProtocolError):
        store.create(
            {"step": "privacy-scan", "inputs": [{"path": "a", "sha256": "0" * 64, "size": 1}], "outputs": out}
        )
    job = store.create(
        {
            "step": "liveportrait",
            "inputs": [{"path": "in/a.bin", "sha256": "0" * 64, "size": 3}],
            "outputs": out,
        }
    )["id"]
    with pytest.raises(ProtocolError, match="checksum"):
        store.receive_input(job, "in/a.bin", iter([b"abc"]), 3)
    with pytest.raises(ProtocolError, match="inputs missing"):
        store.start(job)
    assert not (tmp_path / "s" / job / "work" / "in" / "a.bin").exists()
    with pytest.raises(ProtocolError):
        store.output_path(job, "in/a.bin")  # only declared outputs can be read back


def test_server_state_survives_a_new_store_on_the_same_folder(tmp_path):
    """The web front and the GPU worker can be different processes sharing a volume."""
    launched: list[str] = []
    front = JobStore(tmp_path / "vol", {"liveportrait": fake_liveportrait}, launch=launched.append)
    face, mascot = b"face", b"png"
    import hashlib

    job = front.create(
        {
            "step": "liveportrait",
            "params": {"fps": 25},
            "outputs": list(OUTPUTS),
            "inputs": [
                {"path": "camera/face.mp4", "sha256": hashlib.sha256(face).hexdigest(), "size": len(face)},
                {
                    "path": "mascots/mascot.png",
                    "sha256": hashlib.sha256(mascot).hexdigest(),
                    "size": len(mascot),
                },
            ],
        }
    )["id"]
    front.receive_input(job, "camera/face.mp4", iter([face]), len(face))
    front.receive_input(job, "mascots/mascot.png", [mascot], len(mascot))
    front.start(job)
    assert launched == [job] and front.status(job)["status"] == "queued"
    JobStore(tmp_path / "vol", {"liveportrait": fake_liveportrait}).execute(job)  # the "GPU worker"
    status = front.status(job)
    assert status["status"] == "done"
    assert [o["path"] for o in status["outputs"]] == list(OUTPUTS)


def test_client_only_accepts_the_outputs_it_asked_for(worker, tmp_path):
    url, _, _ = worker
    wanted = outputs_in(tmp_path / "out")
    with pytest.raises(RemoteError, match="not asked for"):
        client(url)._download_all("0" * 32, [{"path": "../../x", "sha256": "0" * 64, "size": 1}], wanted)
    with pytest.raises(RemoteError, match="every output"):
        client(url)._download_all("0" * 32, [{"path": OUTPUTS[0], "sha256": "0" * 64, "size": 1}], wanted)


def _ready_job(store: JobStore) -> str:
    import hashlib

    data = b"face"
    job = store.create(
        {
            "step": "liveportrait",
            "params": {},
            "outputs": ["out/a.mp4"],
            "inputs": [
                {"path": "in/face.mp4", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            ],
        }
    )["id"]
    store.receive_input(job, "in/face.mp4", [data], len(data))
    return job


def test_deleting_a_running_job_stops_it_and_nothing_comes_back(tmp_path):
    import threading

    started, stopped = threading.Event(), threading.Event()

    def slow_step(params: Mapping[str, Any], work: Path, cancelled: Callable[[], bool]) -> None:
        started.set()
        for _ in range(500):
            if cancelled():
                stopped.set()
                break
            threading.Event().wait(0.01)
        (work / "out").mkdir(parents=True, exist_ok=True)  # a step that writes even after cancel
        (work / "out" / "a.mp4").write_bytes(b"late")

    cancelled_handles: list[str] = []
    done = threading.Event()
    store = JobStore(
        tmp_path / "s",
        {"liveportrait": slow_step},
        launch=lambda job_id: (
            threading.Thread(target=lambda: (store.execute(job_id), done.set()), daemon=True).start() or "h-1"
        ),
        cancel=cancelled_handles.append,
    )
    job = _ready_job(store)
    store.start(job)
    assert started.wait(5)
    store.delete(job)
    assert stopped.wait(5) and done.wait(5)
    assert cancelled_handles == ["h-1"]
    assert not (tmp_path / "s" / job).exists()
    with pytest.raises(ProtocolError):
        store.status(job)


def test_old_jobs_are_swept_even_without_a_delete(tmp_path):
    now = [1_000_000.0]
    store = JobStore(
        tmp_path / "s", {"liveportrait": fake_liveportrait}, launch=lambda job_id: None, clock=lambda: now[0]
    )
    old = _ready_job(store)
    now[0] += 2 * 86400
    fresh = _ready_job(store)  # creating a job sweeps
    assert not (tmp_path / "s" / old).exists()
    assert store.status(fresh)["status"] == "created"


def test_a_job_deleted_while_its_step_fails_hard_is_still_removed(tmp_path):
    """Cleanup runs however the step ends, even on a BaseException (a provider's cancellation)."""

    class ProviderCancelled(BaseException):
        pass

    store = JobStore(tmp_path / "s", {}, launch=lambda job_id: "h-2")
    holder: dict[str, str] = {}

    def step(params: Mapping[str, Any], work: Path, cancelled: Callable[[], bool]) -> None:
        (work / "out").mkdir(parents=True, exist_ok=True)
        (work / "out" / "a.mp4").write_bytes(b"partial")
        store.delete(holder["job"])
        (work / "out").mkdir(parents=True, exist_ok=True)
        (work / "out" / "a.mp4").write_bytes(b"late")
        raise ProviderCancelled

    store.steps["liveportrait"] = step
    job = holder["job"] = _ready_job(store)
    store.start(job)
    assert (tmp_path / "s" / ".handles" / job).read_text() == "h-2"
    with pytest.raises(ProviderCancelled):
        store.execute(job)
    assert not (tmp_path / "s" / job).exists()
    assert not (tmp_path / "s" / ".handles" / job).exists()


def test_the_server_sweeps_on_a_timer_and_by_recorded_time(tmp_path):
    import time

    now = [1_000_000.0]
    store = JobStore(
        tmp_path / "s", {"liveportrait": fake_liveportrait}, launch=lambda j: None, clock=lambda: now[0]
    )
    job = _ready_job(store)
    os.utime(tmp_path / "s" / job / "job.json", (0, 0))  # file times are ignored
    store.sweep()
    assert (tmp_path / "s" / job).exists()
    now[0] += 2 * 86400  # a day later, with no new job and no DELETE
    server = serve(store, TOKEN, sweep_every_s=0.01)
    try:
        for _ in range(200):
            if not (tmp_path / "s" / job).exists():
                break
            time.sleep(0.01)
        assert not (tmp_path / "s" / job).exists()
    finally:
        server.shutdown()
        server.server_close()


def test_an_upload_after_a_delete_leaves_nothing(tmp_path):
    import hashlib

    store = JobStore(tmp_path / "s", {"liveportrait": fake_liveportrait}, launch=lambda j: None)
    data = b"face"
    job = store.create(
        {
            "step": "liveportrait",
            "params": {},
            "outputs": ["out/a.mp4"],
            "inputs": [
                {"path": "in/face.mp4", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            ],
        }
    )["id"]

    def chunks():
        yield data
        store.delete(job)  # the client gives up mid-upload

    with pytest.raises(ProtocolError):
        store.receive_input(job, "in/face.mp4", chunks(), len(data))
    assert not (tmp_path / "s" / job).exists()


def test_a_delete_during_launch_still_cancels_the_call(tmp_path):
    cancelled: list[str] = []
    holder: dict[str, str] = {}

    def launch(job_id: str) -> str:
        store.delete(job_id)  # lands before the handle is saved
        return "h-3"

    store = JobStore(
        tmp_path / "s", {"liveportrait": fake_liveportrait}, launch=launch, cancel=cancelled.append
    )
    job = holder["job"] = _ready_job(store)
    store.start(job)
    assert cancelled == ["h-3"]
    assert not (tmp_path / "s" / ".handles" / job).exists()


def test_weights_are_fetched_with_every_exclude_pattern_as_a_pattern(tmp_path):
    from studio.remote.weights import fetch_liveportrait_weights

    calls: list[dict[str, Any]] = []
    fetch_liveportrait_weights(tmp_path / "w", download=lambda **kw: calls.append(kw))
    assert calls == [
        {
            "repo_id": "KwaiVGI/LivePortrait",
            "local_dir": str(tmp_path / "w"),
            "ignore_patterns": ["*.git*", "README.md", "docs/*"],
        }
    ]
