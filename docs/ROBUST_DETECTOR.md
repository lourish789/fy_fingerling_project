# Robust fish detection: any background, any water, crowded scenes

## 1. The problem, measured

Sample photos from outside the original setup (dark fingerlings on a light floor, fish in a
hand) were mostly missed. The cause is the training data, not a setting:

* 332 images, all from one setup (one camera, one water colour, one background).
* At most 14 fish per image (average 2.4), with each fish filling about a third of the image.
* No images without fish, so the model has never learned what "not a fish" looks like.
* Exported with *Resize 512×512 (Stretch)*, so fish were squashed during training.

Things that were tried and **do not** fix it: a lower threshold, grayscale, no CLAHE, and a
larger off-the-shelf model with no training (YOLOE-11s, prompt "fish"). The fix is
retraining on varied, crowded data, which needs a GPU (section 4).

## 2. The retrained counting model (trained on Kaggle, 2026-12-04)

`fish_counter_s.onnx` (YOLO11s) is installed as `models/fish_counter.onnx`.
`fish_counter_n.onnx` (YOLO11n, about 2× faster) is kept in `models/` as the alternative.
Measured with `scripts/evaluate_detector.py` and the app's settings (confidence 0.30, no CLAHE,
adaptive tiling, section 3). The old model is shown at its own setting (0.5).

| Test set | Fish | Old model | New `_s` | New `_n` |
|---|---|---|---|---|
| Own test images (original setup), F1 | 62 | 0.85 | 0.79 | 0.73 |
| FFD dense test, 225 images, recall | 10,979 | 2.3% (44% tiled) | **97.2%** | 96.2% |
| FFD dense test, precision | | 45% (71% tiled) | **98.6%** | 97.9% |
| FFD dense test, count found / true | | 0.05 (0.61 tiled) | **0.99** | 0.98 |
| Large crowded photos (3840×2160, ~470 fry), count / true | 2,820 | – | **0.97** (P 98%, R 95%) | 0.96 |
| Background images (no fish), false fish | 0 | 15 in 5 images | 1 | 0 |

The large-photo rows are mosaics of 3×3 FFD test images with their real labels: the "count
thousands from tray photos" case.

**What this does and does not show:**

* Dense fry counting is solved *for scenes like the training data*. The FFD test images come
  from the same source as the FFD training images, so 97% is an in-distribution result.
* On the original setup the new model is about as good as the old one. The F1 gap
  (0.79 vs 0.85) is 3 fish out of 62, and the old model's extra hits come with false
  boxes, for example on a hand's shadow.
* **Hatchery scenes it has never seen still fail.** On frames from the five held-out
  hatchery videos, it found 5 of about 90 dark fingerlings spread on a white floor, and
  almost nothing in teal tanks, baskets or bowls. Upscaling and lower thresholds don't
  change that: the model has simply never seen these scenes. That is the next step
  (section 4, round 2), and it must be done **before** relying on counts at the hatchery.
* On the user's sample thumbnail (194×148 px, with a text overlay), `_n` found 3 of the 5
  fish with no false box. `_s` found 1, plus a loose box over the fish in the hand.

## 3. What changed in the code

| Change | Where | Why |
|---|---|---|
| **Two-stage detection** | `TwoStageDetector`, `model.counter` in `config/config.yaml` | The single-class counting model finds the fish. The original 3-class model only grades them. Fish it can't grade are counted as stage "unknown". Without `models/fish_counter.onnx`, the app runs exactly as before. |
| **CLAHE per model** | `clahe=` on `OnnxFingerlingDetector`, `model.counter.clahe: false` | The counting model was trained on raw images: CLAHE lowered its recall and added false fish. The grader keeps CLAHE. |
| **Video keeps the validated model** | `model.counter.video: false` | The channel counter's 86.5% was measured with the original model. Live video keeps using it until the new model is validated on the channel (set `true` to switch). |
| **Adaptive tiling** | `adaptive_min_fish_px` (30), `model.tiling.images: auto` | The whole photo is detected first. Tiles are added only if the fish found are shorter than 30 network pixels. Then the tile size is chosen so fish reach the network at about 50 px, the size the model learned. Fixed 640 px tiles magnified them, and the model split them (17% over-count). If nothing is found, no tiles are added (tiles only invented fish on empty scenes). |
| **No double counting** | `adaptive_keep_whole_frac` (0.5) | When tiling, the shrunken whole-image pass keeps only fish too large for a tile. Its loose boxes on small fish otherwise survived next to the sharper tile boxes (precision 0.88 → 0.98 on large crowded photos). |
| **Grader follows the counter** | `TwoStageDetector.detect` | The grader uses the same tiling decision and tile size: 3× faster on large photos. |
| **Seam handling** | `_drop_fragments`, `_suppress_contained` | A fish cut by a tile edge is counted once. |
| **Faster NMS, batched tiles, all CPU cores** | `_nms`, `_predict_crops`, `onnx_threads: null` | Dynamic-batch models process 8 tiles per call. |
| **Dynamic-size models** | input size read from the model's `imgsz` metadata | The Kaggle export has dynamic height and width. |

75 unit tests pass, 15 of them for tiling and two-stage logic.

To evaluate a model with the app's settings:

```bash
python scripts/evaluate_detector.py --model models/fish_counter.onnx --conf 0.3 --no-clahe --tiling auto --adaptive-min-fish-px 30
```

## 4. Training

```bash
python scripts/build_robust_dataset.py         # -> data/robust_fish (819 train, 151 val, 2 test sets)
python scripts/package_training_data.py        # -> output/robust_fish.zip (90 MB)
```

**On Kaggle** (30 free GPU hours a week):

1. kaggle.com > **Create > New Notebook**, then **File > Import Notebook** and choose
   `notebooks/train_robust_detector.ipynb`.
2. Right panel > **Input > + Add Input > Upload** (the upload icon) and drop in
   `output/robust_fish.zip`. Name it, e.g. `aquacount-robust-fish`, and click **Create**.
   Kaggle unzips it automatically; the notebook handles that.
3. Right panel > **Session options**: **Accelerator = GPU T4 x2** (not P100, which current
   PyTorch no longer supports) and **Internet = On** (needs a phone-verified Kaggle account).
4. **Save Version > Save & Run All (Commit)**. It runs in the background for about an hour.
   When it finishes, open that version's **Output** tab and download `fish_counter_s.onnx`
   and `fish_counter_n.onnx`.

**On Google Colab:** put the zip at `MyDrive/aquacount/robust_fish.zip`, open the notebook,
choose Runtime > Change runtime type > **T4 GPU**, then Runtime > Run all.

Back on the AquaCount computer, put the files in `models/`, copy the one to use to
`models/fish_counter.onnx`, run the evaluation command in section 3 at 0.25, 0.30 and 0.35,
and set `model.counter.confidence_threshold`.

### Round 2: hatchery scenes (needed before the hatchery count)

The model needs labelled examples of the scenes it will count. The most valuable data is
**your own**:

1. At the hatchery, set up the counting tray exactly as you will use it (section 5), and take
   100–200 photos: different batches, sizes, densities and lighting. Add frames from the
   other containers you use (basins, bowls), plus 20–30 photos with **no** fish.
2. Label them in your Roboflow workspace with one class, `fish`. Roboflow's auto-label
   (or label assist) drafts boxes for dark fish on a light tray; correct every image.
   Export as **YOLOv8, without Stretch** (no resize, or "fit within").
3. Optionally, also label frames from the ten non-test hatchery videos:
   `python scripts/pseudo_label_frames.py --model models/fish_counter.onnx` drafts labels
   and review sheets in `data/pseudo_labels/review/`. Keep only frames where every fish is
   boxed correctly.
4. Add the export to `scripts/build_robust_dataset.py` (as with `--pseudo`), package, and
   retrain on Kaggle. Keep about 30 of your photos out as a test set and count them by hand,
   so the result can be measured before the real count.

## 5. Counting thousands at the hatchery

A detector counts what it can **see**. Fish piled on top of each other can't be counted
from one photo by any detector, so the method has to make them visible:

1. **Spread each sub-batch in a single layer:** a shallow white or light tray with
   2–3 cm of water, 200–500 fish per photo. Avoid a deep bowl.
2. **Photograph from directly above** with the phone's full resolution (12 MP or more),
   with the tray filling the frame. Large photos of small fish are tiled automatically.
3. **Upload the photos as a batch.** The batch total is the sum.
4. **Calibrate first:** hand-count 3–5 trays and compare (`scripts/calibrate.py`, see
   `docs/HATCHERY_DEPLOYMENT.md`). Use the correction factor only if it is consistent.
5. For flowing fish, use the channel counter (video, line crossing) as validated before.

**Until round 2 is done, test the tray setup first:** photograph 3–5 trays, count them by
hand, and compare. If the counts are far off, that confirms the scene needs round-2 data.

### Speed

Measured on this laptop (i5-6300U, 4 threads), with the CPU already fully loaded by other
programs and on battery, so expect better when plugged in and idle:

| Photo | `_s` counter alone | App (counter + grader) |
|---|---|---|
| Up to 1280 px, or large fish (no tiles needed) | 0.5–0.6 s | about 1.5 s |
| 3840×2160, ~470 small fry (tiled, 1580 px tiles) | 4–5 s | about 17 s under full load |

`_n` takes about half the time of `_s`. To go faster:

1. Plug the laptop in and close other heavy programs. Battery saver and background load
   cost up to 3×.
2. Use `fish_counter_n.onnx`: copy it to `models/fish_counter.onnx`. It has slightly lower
   accuracy (table in section 2).
3. Set `model.counter.grade_stages: false` if stage grading is not needed: it halves the time.
4. INT8 quantisation was tested on the old model. Quantising everything gave zero
   detections. Quantising the backbone only was 1.4× faster but cost 10 points of precision.
   It is not enabled.

## 6. Data sources and licences

* **Fish Fry Dataset (FFD):** Mendeley Data, doi:10.17632/y52ffd3xdc.1, CC BY 4.0
  (1,101 images, 54,705 annotated fry). Used for training and the dense test set.
* **Hatchery videos:** 15 public YouTube videos about catfish fingerling handling, kept in
  `data/external/youtube*` (git-ignored). The copyright belongs to their owners. They are
  used here only for local testing and, after human review, as additional training frames.
  Do not redistribute the frames or the dataset zip that includes them.
* **Background images:** frames checked by eye to contain no fish, from the empty-rig
  video `VID_20260617_151331.mp4` (2 frames with fish removed) and 12 video frames.
