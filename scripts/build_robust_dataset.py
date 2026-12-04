#!/usr/bin/env python
"""
Build the single-class "fish" dataset used to train the robust counting detector.

Why a new dataset: the original model was trained on 332 images from one setup
(one camera, one water colour, all with fish). It misses fish on other
backgrounds and fires on empty water. This dataset mixes:

  * the original 332 annotated images (3 stage classes merged into one "fish" class)
  * the Fish Fry Dataset (FFD), CC BY 4.0, dense scenes with 20-80 fry per image:
      Mendeley Data, doi:10.17632/y52ffd3xdc.1
  * human-checked background frames with no fish (empty rig, slides, hands, drums)
  * optional pseudo-labelled hatchery video frames (--pseudo DIR), produced by
    scripts/pseudo_label_frames.py and reviewed by a person
  * grayscale copies of a share of the training images, so the model cannot rely
    on water or background colour

Output (YOLO format, one class) in data/robust_fish/ with dataset.yaml.

    python scripts/build_robust_dataset.py [--ffd-train 400] [--pseudo data/pseudo_labels]
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[1]
ORIG = ROOT / "data" / "fish_fingerling_yolo"
FFD = ROOT / "data" / "external" / "ffd" / "Fish Fry Dataset"
YT = ROOT / "data" / "external" / "youtube_frames"
RIG_NEG = ROOT / "data" / "external" / "rig_negatives"

# Frames checked by eye to contain no fish (see docs/ROBUST_DETECTOR.md).
YOUTUBE_NEGATIVES = [
    "l3BdhWzINeg_t0001", "l3BdhWzINeg_t0004", "l3BdhWzINeg_t0007", "l3BdhWzINeg_t0010",
    "l3BdhWzINeg_t0040", "l3BdhWzINeg_t0043", "l3BdhWzINeg_t0052", "Hx4ktJkxnWM_t0025",
    "yst6lU2Pqd8_t0032", "yst6lU2Pqd8_t0415", "yst6lU2Pqd8_t0430", "yst6lU2Pqd8_t0446",
]

# Whole videos kept out of training, used only for testing generalisation.
TEST_VIDEOS = {"71zVEXxvPZ4", "rySz5-Z38RI", "J1vnd2MoMRo", "Zncb8s-3G4U", "GoFp4pySfdE"}


def put(img_path: Path, label_lines, out: Path, split: str, name: str, gray: bool = False,
        max_side: int = 1280):
    img = cv2.imread(str(img_path))
    if img is None:
        return False
    h, w = img.shape[:2]
    s = min(1.0, max_side / max(h, w))
    if s < 1:
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    if gray:
        img = cv2.cvtColor(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
    (out / "images" / split).mkdir(parents=True, exist_ok=True)
    (out / "labels" / split).mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out / "images" / split / f"{name}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    (out / "labels" / split / f"{name}.txt").write_text("\n".join(label_lines))
    return True


def yolo_to_single_class(label_file: Path):
    if not label_file.exists():
        return []
    out = []
    for line in label_file.read_text().splitlines():
        t = line.split()
        if len(t) >= 5:
            out.append("0 " + " ".join(t[1:5]))
    return out


def coco_to_yolo(ann_path: Path):
    d = json.loads(ann_path.read_text(encoding="utf-8"))
    imgs = {i["id"]: i for i in d["images"]}
    by_img = {i: [] for i in imgs}
    for a in d["annotations"]:
        im = imgs[a["image_id"]]
        x, y, w, h = a["bbox"]
        W, H = im["width"], im["height"]
        if w <= 1 or h <= 1:
            continue
        by_img[a["image_id"]].append(
            f"0 {(x + w / 2) / W:.6f} {(y + h / 2) / H:.6f} {w / W:.6f} {h / H:.6f}")
    return [(imgs[i]["file_name"], lines) for i, lines in by_img.items()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "robust_fish")
    ap.add_argument("--ffd-train", type=int, default=400, help="FFD train images to use (CPU budget)")
    ap.add_argument("--ffd-val", type=int, default=80)
    ap.add_argument("--gray-frac", type=float, default=0.25, help="share of train images also added in grayscale")
    ap.add_argument("--pseudo", type=Path, default=None, help="reviewed pseudo-label folder (images/, labels/)")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    if args.out.exists():
        shutil.rmtree(args.out)
    out = args.out
    counts = {}

    def add(split, *a, **k):
        if put(*a, out=out, split=split, **k):
            counts[split] = counts.get(split, 0) + 1

    train_items = []  # (path, labels, name) eligible for grayscale copies

    # 1. Original dataset (3 classes -> 1)
    for split_src, split_dst in [("train", "train"), ("val", "val"), ("test", "test")]:
        for img in sorted((ORIG / "images" / split_src).glob("*.jpg")):
            lab = yolo_to_single_class(ORIG / "labels" / split_src / f"{img.stem}.txt")
            name = f"orig_{img.stem[:40]}"
            add(split_dst, img, lab, name=name)
            if split_dst == "train":
                train_items.append((img, lab, name))

    # 2. FFD (fish + dead_fish -> fish)
    if FFD.exists():
        for ann, folder, split_dst, limit in [
            ("instances_train.json", "train", "train", args.ffd_train),
            ("instances_val.json", "validation", "val", args.ffd_val),
            ("instances_test.json", "test", "test_ffd", 10 ** 9),
        ]:
            items = coco_to_yolo(FFD / "annotations" / ann)
            rng.shuffle(items)
            for fname, lines in items[:limit]:
                p = FFD / folder / fname
                name = f"ffd_{Path(fname).stem}"
                add(split_dst, p, lines, name=name)
                if split_dst == "train":
                    train_items.append((p, lines, name))
    else:
        print("FFD not found, skipping:", FFD)

    # 3. Background (no-fish) images: most to train, a few to val so val measures false positives
    negs = [YT / f"{n}.jpg" for n in YOUTUBE_NEGATIVES] + sorted(RIG_NEG.glob("*.jpg"))
    negs = [p for p in negs if p.exists()]
    rng.shuffle(negs)
    n_val = max(2, len(negs) // 6)
    for i, p in enumerate(negs):
        add("val" if i < n_val else "train", p, [], name=f"neg_{p.stem}")

    # 4. Reviewed pseudo-labels from training videos (never from TEST_VIDEOS)
    if args.pseudo and args.pseudo.exists():
        for img in sorted((args.pseudo / "images").glob("*.jpg")):
            if img.stem.split("_t")[0] in TEST_VIDEOS:
                continue
            lab = (args.pseudo / "labels" / f"{img.stem}.txt")
            lines = [l for l in lab.read_text().splitlines() if l.strip()] if lab.exists() else []
            name = f"yt_{img.stem}"
            add("train", img, lines, name=name)
            train_items.append((img, lines, name))

    # 5. Grayscale copies (colour invariance)
    for p, lines, name in rng.sample(train_items, int(len(train_items) * args.gray_frac)):
        add("train", p, lines, name=f"{name}_gray", gray=True)

    (out / "dataset.yaml").write_text(
        f"path: {out.as_posix()}\ntrain: images/train\nval: images/val\ntest: images/test\n"
        f"names:\n  0: fish\nnc: 1\n")
    print("Built", out, counts)


if __name__ == "__main__":
    main()
