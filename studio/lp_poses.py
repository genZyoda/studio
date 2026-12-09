"""Run by LivePortrait's own Python, not by studio:

    cd <LivePortrait> && python lp_poses.py POSES.json

POSES.json: {"source": image, "options": {ArgumentConfig fields}, "out_dir": dir,
             "base": optional closed-mouth image of the same art,
             "poses": [{"name", "lip", "eye", "close", "pout", "purse", "grin", "smile"}, ...]}

Renders still poses of ONE mascot image: the same art, framing and head pose, with only the
mouth (and eyes, for a blink) changed by LivePortrait's retargeting. "lip" / "eye" are target
open ratios (0 closed, about 0.8 wide); "pout", "purse", "grin" and "smile" are LivePortrait's
expression offsets. Each pose is written to <out_dir>/<name>.png at the source image's size.
The models load once; the whole set takes seconds.

With "base" (the artist's own closed-mouth drawing), every pose is laid over the base through ONE
soft mask around the mouth (where any pose differs from the base), so all frames share the base's
eyes, hair and outline exactly and only the mouth ever changes; a pose named in "closed" is the
base itself. LivePortrait can open a drawn mouth well but can't draw a closed one.
"""

import json
import os
import sys

sys.path.insert(0, os.getcwd())

import cv2  # noqa: E402
import numpy as np  # noqa: E402
import torch  # noqa: E402
from src.config.crop_config import CropConfig  # noqa: E402
from src.config.inference_config import InferenceConfig  # noqa: E402
from src.live_portrait_pipeline import LivePortraitPipeline  # noqa: E402
from src.utils.camera import get_rotation_matrix  # noqa: E402
from src.utils.crop import paste_back, prepare_paste_back  # noqa: E402
from src.utils.io import load_img_online  # noqa: E402


def partial_fields(cls, kwargs):
    return cls(**{k: v for k, v in kwargs.items() if hasattr(cls, k)})


def expression(delta, pose):
    """LivePortrait's own retargeting offsets (as in its Gradio app), applied to the source's."""
    pout = pose.get("pout", 0.0)
    purse = pose.get("purse", 0.0)
    grin = pose.get("grin", 0.0)
    smile = pose.get("smile", 0.0)
    close = pose.get("close", 0.0)  # LivePortrait's "lip close <-> open" (negative closes)
    if close:
        delta[0, 19, 1] += close * 0.001
        delta[0, 19, 2] += close * 0.0001
        delta[0, 17, 1] += close * -0.0001
    if pout:
        delta[0, 19, 0] += pout
    if purse:
        delta[0, 14, 1] += purse * 0.001
        delta[0, 3, 1] += purse * -0.0005
        delta[0, 7, 1] += purse * -0.0005
        delta[0, 17, 2] += purse * -0.0005
    if grin:
        delta[0, 20, 2] += grin * -0.001
        delta[0, 20, 1] += grin * -0.001
        delta[0, 14, 1] += grin * -0.001
    if smile:
        delta[0, 20, 1] += smile * -0.01
        delta[0, 14, 1] += smile * -0.02
        delta[0, 17, 1] += smile * 0.0065
        delta[0, 17, 2] += smile * 0.003
        delta[0, 13, 1] += smile * -0.00275
        delta[0, 16, 1] += smile * -0.00275
        delta[0, 3, 1] += smile * -0.0035
        delta[0, 7, 1] += smile * -0.0035
    return delta


@torch.no_grad()
def main():
    spec = json.load(open(sys.argv[1]))
    out_dir = spec["out_dir"]
    os.makedirs(out_dir, exist_ok=True)
    opts = dict(spec.get("options", {}))
    pipe = LivePortraitPipeline(
        inference_cfg=partial_fields(InferenceConfig, opts), crop_cfg=partial_fields(CropConfig, opts)
    )
    w = pipe.live_portrait_wrapper
    cropper = pipe.cropper
    img = load_img_online(spec["source"], mode="rgb", max_dim=4096, n=2)
    crop = cropper.crop_source_image(img, cropper.crop_cfg)
    if crop is None:
        raise SystemExit("lp_poses: no face found in the mascot image")
    lmk = crop["lmk_crop"]
    i_s = w.prepare_source(crop["img_crop_256x256"])
    info = w.get_kp_info(i_s)
    f_s = w.extract_feature_3d(i_s)
    x_s = w.transform_keypoint(info)
    r_s = get_rotation_matrix(info["pitch"], info["yaw"], info["roll"])
    mask = prepare_paste_back(w.inference_cfg.mask_crop, crop["M_c2o"], dsize=(img.shape[1], img.shape[0]))
    frames = {}
    for pose in spec["poses"]:
        if pose.get("closed"):
            continue
        delta = expression(info["exp"].clone(), pose)
        x_d = info["scale"] * (info["kp"] @ r_s + delta) + info["t"]
        if pose.get("eye") is not None:
            x_d = x_d + w.retarget_eye(x_s, w.calc_combined_eye_ratio([[float(pose["eye"])]], lmk))
        if pose.get("lip") is not None:
            x_d = x_d + w.retarget_lip(x_s, w.calc_combined_lip_ratio([[float(pose["lip"])]], lmk))
        x_d = w.stitching(x_s, x_d)
        out = w.parse_output(w.warp_decode(f_s, x_s, x_d)["out"])[0]
        frames[pose["name"]] = paste_back(out, crop["M_c2o"], img, mask)
    if spec.get("base"):
        base = load_img_online(spec["base"], mode="rgb", max_dim=4096, n=2)
        if base.shape != img.shape:
            raise SystemExit("lp_poses: the base image must be the same size as the source")
        soft = mouth_mask(base, list(frames.values()), spec.get("threshold", 40))
        frames = {k: blend(base, f, soft) for k, f in frames.items()}
        for pose in spec["poses"]:
            if pose.get("closed"):
                frames[pose["name"]] = base
    for pose in spec["poses"]:
        path = os.path.join(out_dir, pose["name"] + ".png")
        cv2.imwrite(path + ".part.png", cv2.cvtColor(frames[pose["name"]], cv2.COLOR_RGB2BGR))
        os.replace(path + ".part.png", path)
        print(f"[lp_poses] {pose['name']}", flush=True)


def mouth_mask(base, frames, threshold):
    """One soft mask over the mouth: the largest blob where any pose differs from the base."""
    diff = np.zeros(base.shape[:2], np.uint8)
    for f in frames:
        d = cv2.absdiff(f, base).max(axis=2)
        diff = np.maximum(diff, d)
    hard = (diff > threshold).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(hard)
    if n < 2:
        raise SystemExit("lp_poses: no pose opened the mouth; is the mascot's image an open mouth?")
    biggest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    x, y, w, h = (int(v) for v in stats[biggest, :4])
    pad = max(w, h) // 4
    ellipse = np.zeros(base.shape[:2], np.uint8)
    center = (x + w // 2, y + h // 2)
    cv2.ellipse(ellipse, center, (w // 2 + pad, h // 2 + pad), 0, 0, 360, 255, -1)
    k = 2 * (pad // 2) + 1
    return cv2.GaussianBlur(ellipse, (k, k), 0).astype(np.float32) / 255.0


def blend(base, frame, soft):
    """Lay the pose's mouth over the base, first shifting its colours to the base's skin tone
    (measured where the mask is on but the two images agree), so no halo shows at the edge."""
    b = base.astype(np.float32)
    f = frame.astype(np.float32)
    near = (soft > 0.05) & (np.abs(f - b).max(axis=2) < 40)
    if near.any():
        f = f + (b[near].mean(axis=0) - f[near].mean(axis=0))
    a = soft[..., None]
    return np.clip(f * a + b * (1 - a), 0, 255).round().astype(np.uint8)


if __name__ == "__main__":
    main()
