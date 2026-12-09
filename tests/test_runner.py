"""--runner remote end to end against a local mock worker: the mascot's LivePortrait stage goes
over real HTTP to the reference server, whose 'LivePortrait' is a fake. Synthetic files only."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from studio import runner
from studio.remote.client import RemoteConfig, RemoteError, RemoteRunner
from studio.remote.server import JobStore, serve
from studio.remote.worker_steps import JobSpecError, lp_spec

TOKEN = "test-token-not-a-secret"


def fake_liveportrait(
    params: Mapping[str, Any], work: Path, cancelled: Callable[[], bool] = lambda: False
) -> None:
    """What the worker would do, minus the model: one 'animated' chunk per driving clip."""
    spec = lp_spec(params, work)
    image = Path(spec["source"]).read_bytes()
    for job in spec["jobs"]:
        Path(job["output"]).write_bytes(b"ANIMATED:" + image + b":" + Path(job["driving"]).read_bytes())


@pytest.fixture
def worker(tmp_path: Path) -> Iterator[tuple[RemoteRunner, Path]]:
    store = JobStore(tmp_path / "server", {"liveportrait": fake_liveportrait})
    server = serve(store, TOKEN)
    client = RemoteRunner(
        RemoteConfig(url=f"http://127.0.0.1:{server.server_address[1]}", token=TOKEN, poll_interval_s=0.01)
    )
    yield client, tmp_path / "server"
    server.shutdown()
    server.server_close()


def make_spec(tmp_path: Path, n: int = 3) -> dict[str, Any]:
    mdir = tmp_path / "work" / "mascot"
    (mdir / "driving").mkdir(parents=True)
    (mdir / "chunks").mkdir()
    image = tmp_path / "mascots" / "demo" / "open.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"PNG")
    jobs = []
    for i in range(n):
        drv = mdir / "driving" / f"c{i}.mp4"
        drv.write_bytes(f"drive-{i}".encode())
        jobs.append({"driving": str(drv), "output": str(mdir / "chunks" / f"c{i}.mp4")})
    return {"source": str(image), "options": {"flag_pasteback": True, "output_dir": "/etc"}, "jobs": jobs}


def test_liveportrait_runs_remotely_and_the_chunks_land_where_the_mascot_step_expects(worker, tmp_path):
    client, server_root = worker
    spec = make_spec(tmp_path)
    runner.liveportrait_remote(spec, client)
    for i, job in enumerate(spec["jobs"]):
        assert Path(job["output"]).read_bytes() == f"ANIMATED:PNG:drive-{i}".encode()
    assert [
        p.name for p in server_root.iterdir() if not p.name.startswith(".")
    ] == []  # nothing left on the worker


def test_finished_chunks_are_not_sent_again(worker, tmp_path):
    client, _ = worker
    spec = make_spec(tmp_path)
    Path(spec["jobs"][0]["output"]).write_bytes(b"done before")
    sent: list[dict[str, Any]] = []
    real_run = client.run

    def spy(step, params, inputs, outputs):
        sent.append({"inputs": sorted(inputs), "outputs": sorted(outputs)})
        return real_run(step, params, inputs, outputs)

    client.run = spy  # type: ignore[method-assign]
    runner.liveportrait_remote(spec, client)
    assert sent == [
        {
            "inputs": ["driving/c1.mp4", "driving/c2.mp4", "source/open.png"],
            "outputs": ["chunks/c1.mp4", "chunks/c2.mp4"],
        }
    ]
    assert Path(spec["jobs"][0]["output"]).read_bytes() == b"done before"
    sent.clear()
    runner.liveportrait_remote(spec, client)  # everything done: no job at all
    assert sent == []


def test_the_worker_ignores_options_that_could_point_outside_its_folder(tmp_path):
    params = {
        "source": "source/open.png",
        "options": {"flag_pasteback": True, "output_dir": "/etc", "source": "/x"},
        "jobs": [{"driving": "driving/a.mp4", "output": "chunks/a.mp4"}],
    }
    spec = lp_spec(params, tmp_path)
    assert spec["options"] == {"flag_pasteback": True}
    assert spec["source"] == str(tmp_path / "source" / "open.png")
    assert spec["jobs"][0]["output"] == str(tmp_path / "chunks" / "a.mp4")
    with pytest.raises(JobSpecError):
        lp_spec({**params, "jobs": [{"driving": "../a.mp4", "output": "chunks/a.mp4"}]}, tmp_path)
    with pytest.raises(JobSpecError):
        lp_spec({**params, "options": {"scale": {"nested": 1}}}, tmp_path)


def test_runner_choice_and_the_heavy_slot():
    assert runner.selected({}) == "local"
    assert not runner.offloads("mascot", {})
    assert runner.offloads("mascot", {runner.ENV: "remote"})
    assert not runner.offloads("render", {runner.ENV: "remote"})
    with pytest.raises(SystemExit):
        runner.selected({runner.ENV: "gpu"})


def test_remote_needs_its_endpoint_and_token_before_any_work():
    with pytest.raises(RemoteError, match="STUDIO_REMOTE_URL and STUDIO_REMOTE_TOKEN"):
        runner.remote_client({}, keychain=lambda service: None)
    items = {"studio-remote-url": "https://w.example", "studio-remote-token": "k"}
    assert runner.remote_client({}, keychain=items.get).config.url == "https://w.example"


def test_cli_estimate_prints_the_table(tmp_path, capsys):
    from studio.cli import main

    work = tmp_path / "w"
    work.mkdir()
    (work / "source.json").write_text(json.dumps({"duration": 600.0}))
    main(["estimate", str(work)])
    out = capsys.readouterr().out
    assert (
        "Recording: 10.0 min" in out
        and "Cloudflare Containers standard-4" in out
        and "RunPod Serverless RTX 4090" in out
    )
