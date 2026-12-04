# Robust fish detection: any background, any water, crowded scenes

## 1. The problem, measured

Sample photos from outside the original setup (dark fingerlings on a light floor, fish in a
hand) were mostly missed. The cause is the training data, not a setting:

* 332 images, all from one setup (one camera, one water colour, one background).
* At most 14 fish per image (average 2.4), with each fish filling about a third of the image.
* No images without fish, so the model has never learned what "not a fish" looks like.
* Exported with *Resize 512×512 (Stretch)*, so fish were squashed during training.

Measured with `scripts/evaluate_detector.py` (production ONNX path, confidence 0.5):

| Test set | Fish | Recall | Precision | Count found |
|---|---|---|---|---|
| Own test images (original setup) | 62 | 80.6% | 89.3% | 90% of true |
| FFD dense test, 225 images, 20–80 fry each | 10,979 | **2.3%** | 44.5% | **5% of true** |
| Same, with tiled inference (no retraining) | 10,979 | 43.9% | 71.4% | 61% of true |
| Background images (no fish), tiled | 0 | – | – | 15 false fish in 5 images |

On frames from five hatchery videos held out entirely, the current model found 3 boxes
for about 25 dark fish on a white floor, 4 boxes for about 90, and nothing at all on 7
of 12 frames (bowls, baskets, tanks).

Things that were tried and **do not** fix it:

* **Lower threshold / grayscale / no CLAHE:** grayscale raised the scores on the sample
  but added a false box on the palm.
* **A larger off-the-shelf model with no training** (YOLOE-11s, open-vocabulary, prompt
  "fish"): it detected almost nothing on the hatchery frames.

**The fix is retraining on varied, crowded data. Training needs a GPU:** this laptop
(i5-6300U, no GPU) needs about an hour per epoch, and a free Colab/Kaggle T4 does the
whole job in about an hour.

## 2. What changed in the code

| Change | Where | Why |
|---|---|---|
| **Two-stage detection** | `TwoStageDetector` in `src/models/onnx_detector.py`, `model.counter` in `config/config.yaml` | A single-class counting model (`models/fish_counter.onnx`) finds the fish. The original 3-class model only grades them. Fish it can't grade are still counted, as stage "unknown". Until `fish_counter.onnx` exists, the app runs exactly as before. |
| **Tiled inference** | `OnnxFingerlingDetector.detect(tiled=...)`, `model.tiling` | A large photo is also cut into overlapping 640 px tiles at full resolution, so small fish are not shrunk away. Default: on for large still images, off for live video (CPU cost). |
| **Seam handling** | `_drop_fragments`, `_suppress_contained` | A fish cut by a tile edge is counted once, even when the fragment scores higher than the whole fish (found by a unit test and fixed). |
| **Faster NMS** | `_nms` | OpenCV's C++ NMS above 200 candidates: identical results in 60 random checks, 3× faster on crowded images. |
| **Batched tiles** | `_predict_crops` | Models exported with `dynamic=True` process 8 tiles per call. |
| **All CPU cores** | `onnx_threads: null` | Previously capped at 4. |
| **YOLO26 / end-to-end export support** | `_decode` | NMS-free models load too. |

Non-tiled output was checked identical to the previous code on all 66 validation images.
68 unit tests pass, 8 of them new (tile layout, seam merge, two-stage grading).

## 3. Training the counting model (about 1 hour, free GPU)

```bash
python scripts/build_robust_dataset.py         # -> data/robust_fish (819 train, 151 val, 2 test sets)
python scripts/package_training_data.py        # -> output/robust_fish.zip (90 MB)
```

Upload `output/robust_fish.zip` to Google Drive (`MyDrive/aquacount/`) or as a Kaggle dataset.
Open `notebooks/train_robust_detector.ipynb` in Colab or Kaggle with a GPU and run all
cells. It trains YOLO11n and YOLO11s, reports both on the two test sets, and exports
`fish_counter_n.onnx` and `fish_counter_s.onnx`.

Back on the AquaCount computer:

```bash
copy fish_counter_s.onnx models\fish_counter.onnx
python scripts/evaluate_detector.py --model models/fish_counter.onnx --tiling on --conf 0.25
python scripts/evaluate_detector.py --model models/fish_counter.onnx --tiling on --conf 0.35
python scripts/evaluate_detector.py --model models/fish_counter.onnx --tiling on --conf 0.50
```

Pick the threshold whose *count ratio* is closest to 1.00 with few false fish on the
backgrounds, then set `model.counter.confidence_threshold` in `config/config.yaml`.
Use `fish_counter_n.onnx` instead if the laptop is too slow with `_s`.

### Round 2: hatchery scenes

The first model has seen FFD's dense fry but no hatchery footage labels. To add them:

```bash
python scripts/pseudo_label_frames.py --model models/fish_counter.onnx
```

Review every sheet in `data/pseudo_labels/review/` and delete any frame with a missed
fish or a wrong box. Then rebuild with `--pseudo data/pseudo_labels`, package and retrain.
Best of all, add **your own** photos and videos from the hatchery where you will count:
label 100–200 frames in your Roboflow workspace (export *without* Stretch) and add them.
The five held-out test videos are never used for training.

## 4. Counting thousands at the hatchery

A detector counts what it can **see**. Fish piled on top of each other can't be counted
from one photo by any detector, so the method has to make them visible:

1. **Spread each sub-batch in a single layer:** a shallow white or light tray with
   2–3 cm of water, 200–500 fish per photo. Avoid a deep bowl.
2. **Photograph from directly above** with the phone's full resolution (12 MP or more),
   with the tray filling the frame. Tiling switches on automatically for large photos.
3. **Upload the photos as a batch.** The batch total is the sum.
4. **Calibrate first:** hand-count 3–5 trays and compare (`scripts/calibrate.py`, see
   `docs/HATCHERY_DEPLOYMENT.md`). Use the correction factor only if it is consistent.
5. For flowing fish, use the channel counter (video, line crossing) as validated before.

### Speed

Tiled counting costs one network pass per 640 px tile, and that pass is about 95% of the
time (profiled). A 15-megapixel photo is about 60 tiles. On this laptop (i5-6300U) a tile
took 0.4–1.3 s depending on load: it was on battery at 18% with another project's tests
using all the CPU. So one large photo takes roughly 0.5–1.5 minutes, and 25 photos
(10,000 fish) 15–35 minutes. To go faster, in order of effect:

1. Plug the laptop in and close other heavy programs. Battery saver and background load
   cost up to 3×.
2. Use `fish_counter_n.onnx` (nano), about 2–3× faster than `_s`.
3. If fish are large in the photo (over 60 px long), raise `model.tiling.tile_size` to 960
   or 1280. That gives fewer tiles, about 2–4× faster. Re-check accuracy with the evaluator.
4. INT8 quantisation was tested on the current model. Quantising everything gave zero
   detections. Quantising the backbone only was 1.4× faster but moved precision from 89% to
   79%, so it needs threshold re-tuning on the new model before use. It is not enabled.

## 5. Data sources and licences

* **Fish Fry Dataset (FFD):** Mendeley Data, doi:10.17632/y52ffd3xdc.1, CC BY 4.0
  (1,101 images, 54,705 annotated fry). Used for training and the dense test set.
* **Hatchery videos:** 15 public YouTube videos about catfish fingerling handling, kept in
  `data/external/youtube*` (git-ignored). The copyright belongs to their owners. They are
  used here only for local testing and, after human review, as additional training frames.
  Do not redistribute the frames or the dataset zip that includes them.
* **Background images:** frames checked by eye to contain no fish, from the empty-rig
  video `VID_20260617_151331.mp4` (2 frames with fish removed) and 12 video frames.
