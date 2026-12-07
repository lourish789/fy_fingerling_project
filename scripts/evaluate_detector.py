#!/usr/bin/env python
"""
Evaluate a detector (ONNX, through the production code path) on labelled image sets.

For counting, what matters is how many fish the model finds and how many it
invents, so every class is treated as "fish" here:

  * precision / recall / F1 at IoU 0.5 (greedy one-to-one matching)
  * count MAE per image and total predicted / total true ("count ratio")
  * false detections on background images (no fish)
  * milliseconds per image on this CPU

    python scripts/evaluate_detector.py --model models/best.onnx
    python scripts/evaluate_detector.py --model models/best.onnx --tiling on --conf 0.35
    python scripts/evaluate_detector.py --model models/fish_counter.onnx --tiling auto --out report.json

The counting model as the app runs it (no CLAHE, adaptive tiling):

    python scripts/evaluate_detector.py --model models/fish_counter.onnx --conf 0.3 --no-clahe         --tiling auto --adaptive-min-fish-px 30

Sets (YOLO layout, images/ + labels/ side by side) default to the ones built by
scripts/build_robust_dataset.py. Add more with --set NAME=IMAGES_DIR.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from models.onnx_detector import OnnxFingerlingDetector  # noqa: E402

DEFAULT_SETS = {
    "own_test": ROOT / "data/robust_fish/images/test",
    "ffd_dense_test": ROOT / "data/robust_fish/images/test_ffd",
    "backgrounds": ROOT / "data/robust_fish/images/val",  # only neg_* images are used
}


def load_gt(img_path: Path, w: int, h: int) -> np.ndarray:
    lab = img_path.parents[1].parent / "labels" / img_path.parent.name / f"{img_path.stem}.txt"
    boxes = []
    if lab.exists():
        for line in lab.read_text().splitlines():
            t = line.split()
            if len(t) >= 5:
                cx, cy, bw, bh = (float(v) for v in t[1:5])
                boxes.append([(cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h])
    return np.array(boxes, dtype=float).reshape(-1, 4)


def match(pred: np.ndarray, gt: np.ndarray, thr: float = 0.5) -> int:
    """Greedy one-to-one matching (pred sorted by confidence). Returns true positives."""
    if not len(pred) or not len(gt):
        return 0
    used = np.zeros(len(gt), bool)
    tp = 0
    for p in pred:
        ix = np.maximum(0, np.minimum(gt[:, 2], p[2]) - np.maximum(gt[:, 0], p[0]))
        iy = np.maximum(0, np.minimum(gt[:, 3], p[3]) - np.maximum(gt[:, 1], p[1]))
        inter = ix * iy
        union = (p[2] - p[0]) * (p[3] - p[1]) + (gt[:, 2] - gt[:, 0]) * (gt[:, 3] - gt[:, 1]) - inter
        iou = np.where(used, 0, inter / np.maximum(union, 1e-9))
        j = int(np.argmax(iou))
        if iou[j] >= thr:
            used[j] = True
            tp += 1
    return tp


def evaluate(det: OnnxFingerlingDetector, name: str, folder: Path, tiling: str, limit: int):
    imgs = sorted(p for p in folder.glob("*.jpg"))
    if name == "backgrounds":
        imgs = [p for p in imgs if p.stem.startswith("neg_")]
    if limit:
        imgs = imgs[:limit]
    tot = dict(images=0, gt=0, pred=0, tp=0, abs_err=0.0, ms=0.0, fp_images=0)
    for p in imgs:
        im = cv2.imread(str(p))
        if im is None:
            continue
        h, w = im.shape[:2]
        gt = load_gt(p, w, h)
        t = time.perf_counter()
        dets = det.detect(im, tiled={"on": True, "off": False}.get(tiling))
        tot["ms"] += (time.perf_counter() - t) * 1000
        dets.sort(key=lambda d: -d["confidence"])
        pred = np.array([d["bbox"] for d in dets], dtype=float).reshape(-1, 4)
        tot["images"] += 1
        tot["gt"] += len(gt)
        tot["pred"] += len(pred)
        tot["tp"] += match(pred, gt)
        tot["abs_err"] += abs(len(pred) - len(gt))
        tot["fp_images"] += int(len(gt) == 0 and len(pred) > 0)
    n = max(tot["images"], 1)
    prec = tot["tp"] / max(tot["pred"], 1)
    rec = tot["tp"] / max(tot["gt"], 1)
    return {
        "set": name, "images": tot["images"], "true_fish": tot["gt"], "predicted": tot["pred"],
        "precision": round(prec, 3), "recall": round(rec, 3),
        "f1": round(2 * prec * rec / max(prec + rec, 1e-9), 3),
        "count_mae": round(tot["abs_err"] / n, 2),
        "count_ratio": round(tot["pred"] / tot["gt"], 3) if tot["gt"] else None,
        "false_detections_on_backgrounds": tot["pred"] if tot["gt"] == 0 else None,
        "ms_per_image": round(tot["ms"] / n),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", type=Path, default=ROOT / "models/best.onnx")
    ap.add_argument("--conf", type=float, default=0.5)
    ap.add_argument("--tiling", choices=["off", "on", "auto"], default="off")
    ap.add_argument("--tile-size", type=int, default=640)
    ap.add_argument("--no-clahe", action="store_true",
                    help="no CLAHE (use for the counting model, as the app does: model.counter.clahe false)")
    ap.add_argument("--adaptive-min-fish-px", type=float, default=0,
                    help="with --tiling auto: adaptive tiling as in the app (model.tiling.adaptive_min_fish_px, 30)")
    ap.add_argument("--set", action="append", default=[], help="NAME=IMAGES_DIR (YOLO layout)")
    ap.add_argument("--only", nargs="*", help="evaluate only these set names")
    ap.add_argument("--limit", type=int, default=0, help="max images per set (0 = all)")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    sets = dict(DEFAULT_SETS)
    for s in args.set:
        k, v = s.split("=", 1)
        sets[k] = Path(v)
    if args.only:
        sets = {k: v for k, v in sets.items() if k in args.only}

    det = OnnxFingerlingDetector(str(args.model), confidence_threshold=args.conf,
                                 tiling_mode=args.tiling, tile_size=args.tile_size,
                                 clahe=not args.no_clahe,
                                 adaptive_min_fish_px=args.adaptive_min_fish_px or None)

    rows = []
    for name, folder in sets.items():
        if not folder.exists():
            print(f"skip {name}: {folder} not found")
            continue
        r = evaluate(det, name, folder, args.tiling, args.limit)
        rows.append(r)

    print(f"\nModel {args.model.name}  conf {args.conf}  tiling {args.tiling}"
          f"  CLAHE {'off' if args.no_clahe else 'on'}")
    print(f"{'set':<16}{'imgs':>5}{'true':>7}{'pred':>7}{'P':>7}{'R':>7}{'F1':>7}{'MAE':>7}{'ratio':>7}{'ms':>7}")
    for r in rows:
        ratio = "-" if r["count_ratio"] is None else f"{r['count_ratio']:.2f}"
        print(f"{r['set']:<16}{r['images']:>5}{r['true_fish']:>7}{r['predicted']:>7}{r['precision']:>7.3f}"
              f"{r['recall']:>7.3f}{r['f1']:>7.3f}{r['count_mae']:>7.2f}{ratio:>7}{r['ms_per_image']:>7}")
    if args.out:
        args.out.write_text(json.dumps({"model": str(args.model), "conf": args.conf, "tiling": args.tiling,
                                        "results": rows}, indent=2))
        print("saved", args.out)


if __name__ == "__main__":
    main()
