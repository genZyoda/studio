"""Run by LivePortrait's own Python, not by studio:

    cd <LivePortrait> && python lp_worker.py JOBS.json

JOBS.json: {"source": image, "options": {ArgumentConfig fields}, "jobs": [{"driving", "output"}]}

Loads the LivePortrait models ONCE, then animates each short driving chunk in turn. A chunk
whose output already exists is skipped, so a stopped run resumes where it left off. Memory
stays flat: each chunk is a few hundred small frames, and caches are emptied between chunks.
"""

import gc
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.getcwd())

import torch  # noqa: E402
from src.config.argument_config import ArgumentConfig  # noqa: E402
from src.config.crop_config import CropConfig  # noqa: E402
from src.config.inference_config import InferenceConfig  # noqa: E402
from src.live_portrait_pipeline import LivePortraitPipeline  # noqa: E402


def partial_fields(cls, kwargs):
    return cls(**{k: v for k, v in kwargs.items() if hasattr(cls, k)})


def main():
    spec = json.load(open(sys.argv[1]))
    todo = [j for j in spec["jobs"] if not os.path.exists(j["output"])]
    print(f"[lp_worker] {len(spec['jobs']) - len(todo)} chunks done, {len(todo)} to go", flush=True)
    if not todo:
        return
    tmp = tempfile.mkdtemp(prefix="lp-", dir=os.path.dirname(todo[0]["output"]))
    base = dict(spec.get("options", {}))
    base.update(source=spec["source"], driving=todo[0]["driving"], output_dir=tmp)
    args0 = ArgumentConfig(**{k: v for k, v in base.items() if hasattr(ArgumentConfig, k)})
    pipe = LivePortraitPipeline(
        inference_cfg=partial_fields(InferenceConfig, args0.__dict__),
        crop_cfg=partial_fields(CropConfig, args0.__dict__),
    )
    for i, job in enumerate(todo):
        t0 = time.time()
        base.update(driving=job["driving"])
        args = ArgumentConfig(**{k: v for k, v in base.items() if hasattr(ArgumentConfig, k)})
        wfp, wfp_concat = pipe.execute(args)
        part = job["output"] + ".part.mp4"
        shutil.move(wfp, part)
        os.replace(part, job["output"])
        for leftover in (wfp_concat, os.path.splitext(job["driving"])[0] + ".pkl"):
            if leftover and os.path.exists(leftover):
                os.remove(leftover)
        del wfp, wfp_concat
        gc.collect()
        if torch.backends.mps.is_available():
            torch.mps.empty_cache()
        print(f"[lp_worker] chunk {i + 1}/{len(todo)} done in {time.time() - t0:.1f} s", flush=True)
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
