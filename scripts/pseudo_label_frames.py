#!/usr/bin/env python
"""
Round-2 training data: let a trained counting model label hatchery frames, then
have a person approve or reject each frame before it is used for training.

    python scripts/pseudo_label_frames.py --model models/fish_counter.onnx \
        --frames data/external/youtube_frames --out data/pseudo_labels

Writes data/pseudo_labels/{images,labels}/ (YOLO, one class) and review sheets in
data/pseudo_labels/review/. Open each sheet. If any frame has a missed fish or a box
on something that is not a fish, delete that frame's image and .txt. Then:

    python scripts/build_robust_dataset.py --pseudo data/pseudo_labels
    python scripts/package_training_data.py      # and retrain with the notebook

Frames from the held-out test videos (TEST_VIDEOS in build_robust_dataset.py) are
always skipped, so the test stays honest.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from models.onnx_detector import OnnxFingerlingDetector  # noqa: E402
from build_robust_dataset import TEST_VIDEOS  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", type=Path, default=ROOT / "models" / "fish_counter.onnx")
    ap.add_argument("--frames", type=Path, default=ROOT / "data" / "external" / "youtube_frames")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "pseudo_labels")
    ap.add_argument("--conf", type=float, default=0.5, help="only confident boxes become labels")
    ap.add_argument("--min-fish", type=int, default=1, help="skip frames with fewer fish than this")
    args = ap.parse_args()

    # Same settings as the app uses for the counting model: no CLAHE, adaptive tiling.
    det = OnnxFingerlingDetector(str(args.model), confidence_threshold=args.conf, tiling_mode="auto",
                                 clahe=False, adaptive_min_fish_px=30)
    for sub in ("images", "labels", "review"):
        (args.out / sub).mkdir(parents=True, exist_ok=True)

    thumbs, kept = [], 0
    for p in sorted(args.frames.glob("*.jpg")):
        if p.stem.split("_t")[0] in TEST_VIDEOS:
            continue
        im = cv2.imread(str(p))
        if im is None:
            continue
        dets = det.detect(im)
        if len(dets) < args.min_fish:
            continue
        h, w = im.shape[:2]
        lines = []
        vis = im.copy()
        for d in dets:
            x1, y1, x2, y2 = d["bbox"]
            lines.append(f"0 {(x1 + x2) / 2 / w:.6f} {(y1 + y2) / 2 / h:.6f} {(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}")
            cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.imwrite(str(args.out / "images" / p.name), im, [cv2.IMWRITE_JPEG_QUALITY, 92])
        (args.out / "labels" / f"{p.stem}.txt").write_text("\n".join(lines))
        s = 480 / max(h, w)
        t = cv2.resize(vis, (int(w * s), int(h * s)))
        t = cv2.copyMakeBorder(t, 0, 480 - t.shape[0], 0, 480 - t.shape[1], cv2.BORDER_CONSTANT)
        cv2.putText(t, f"{p.stem}  ({len(dets)})", (6, 22), 0, 0.55, (0, 255, 255), 2)
        thumbs.append(t)
        kept += 1

    for i in range(0, len(thumbs), 9):
        page = thumbs[i:i + 9] + [np.zeros_like(thumbs[0])] * (9 - len(thumbs[i:i + 9]))
        sheet = np.vstack([np.hstack(page[r * 3:r * 3 + 3]) for r in range(3)])
        cv2.imwrite(str(args.out / "review" / f"sheet_{i // 9:03d}.jpg"), sheet)
    print(f"Labelled {kept} frames -> {args.out}. Review the sheets in {args.out / 'review'} before training.")


if __name__ == "__main__":
    main()
