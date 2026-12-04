#!/usr/bin/env python
"""
Zip data/robust_fish (built by scripts/build_robust_dataset.py) for GPU training on
Google Colab or Kaggle with notebooks/train_robust_detector.ipynb.

    python scripts/package_training_data.py      ->  output/robust_fish.zip
"""

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
src = ROOT / "data" / "robust_fish"
if not (src / "dataset.yaml").exists():
    sys.exit("data/robust_fish not found: run scripts/build_robust_dataset.py first")
out = ROOT / "output" / "robust_fish"
out.parent.mkdir(exist_ok=True)
path = shutil.make_archive(str(out), "zip", root_dir=src.parent, base_dir=src.name)
print(f"Wrote {path} ({Path(path).stat().st_size / 1e6:.0f} MB). Upload it as described in the notebook.")
