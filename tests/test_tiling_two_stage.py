"""
Tiled inference and two-stage (count + grade) logic, tested without a real model.

    python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from models.onnx_detector import OnnxFingerlingDetector, TwoStageDetector  # noqa: E402


def make_detector(**kw):
    """A detector instance without loading a model: only the pure-Python logic is used."""
    d = OnnxFingerlingDetector.__new__(OnnxFingerlingDetector)
    d.confidence_threshold = 0.3
    d.iou_threshold = 0.5
    d.input_size = 640
    d.size_consistency_enabled = False
    d.tiling_mode = kw.get("tiling_mode", "auto")
    d.tile_size = kw.get("tile_size", 640)
    d.tile_overlap = kw.get("tile_overlap", 0.2)
    d.containment_threshold = 0.8
    d.max_detections = 10000
    d.class_names = ["fish"]
    d.dynamic_batch = False
    d.end2end = False
    return d


class TileLayoutTests(unittest.TestCase):

    def test_tiles_cover_whole_image_with_overlap(self):
        d = make_detector()
        for h, w in [(1080, 1920), (3000, 4000), (640, 640), (700, 2000)]:
            origins = d._tile_origins(h, w)
            covered = np.zeros((h, w), bool)
            for y, x in origins:
                covered[y:y + 640, x:x + 640] = True
            self.assertTrue(covered.all(), (h, w))
            for y, x in origins:
                self.assertLessEqual(y + 640, max(h, 640))
                self.assertLessEqual(x + 640, max(w, 640))

    def test_auto_tiling_only_for_large_images(self):
        d = make_detector(tiling_mode="auto")
        self.assertFalse(d.should_tile(np.zeros((1080, 1080, 3), np.uint8)))
        self.assertTrue(d.should_tile(np.zeros((3000, 4000, 3), np.uint8)))
        self.assertFalse(d.should_tile(np.zeros((3000, 4000, 3), np.uint8), tiled=False))
        self.assertTrue(make_detector(tiling_mode="on").should_tile(np.zeros((100, 100, 3), np.uint8)))


class SeamMergeTests(unittest.TestCase):

    def _run(self, per_crop):
        """per_crop: list of (boxes, scores) in each crop's own coordinates, in crop order."""
        d = make_detector(tiling_mode="on")
        d._predict_crops = lambda crops, apply_clahe: [
            (np.array(b, np.float32).reshape(-1, 4), np.array(s, np.float32), np.zeros(len(s), int))
            for b, s in per_crop]
        return d

    def test_fish_cut_by_tile_seam_is_counted_once(self):
        frame = np.zeros((640, 1152, 3), np.uint8)  # two tiles: x = 0 and x = 512
        d = make_detector(tiling_mode="on")
        self.assertEqual(d._tile_origins(640, 1152), [(0, 0), (0, 512)])
        # One fish spans x = 600..700. Full frame sees all of it; tile 1 sees x 600..640
        # (a fragment); tile 2 sees all of it (x 88..188 in its own coordinates).
        per_crop = [([[600, 300, 700, 330]], [0.6]),
                    ([[600, 300, 640, 330]], [0.9]),
                    ([[88, 300, 188, 330]], [0.8])]
        d._predict_crops = lambda crops, apply_clahe: [
            (np.array(b, np.float32), np.array(s, np.float32), np.zeros(1, int)) for b, s in per_crop]
        dets = d.detect(frame)
        self.assertEqual(len(dets), 1)
        self.assertEqual(dets[0]["bbox"], [600, 300, 700, 330])

    def test_separate_fish_in_different_tiles_all_kept(self):
        frame = np.zeros((640, 1152, 3), np.uint8)
        d = make_detector(tiling_mode="on")
        per_crop = [([], []), ([[10, 10, 60, 30], [300, 300, 350, 320]], [0.9, 0.8]),
                    ([[500, 100, 560, 130]], [0.7])]
        d._predict_crops = lambda crops, apply_clahe: [
            (np.array(b, np.float32).reshape(-1, 4), np.array(s, np.float32), np.zeros(len(s), int))
            for b, s in per_crop]
        self.assertEqual(len(d.detect(frame)), 3)

    def test_touching_fish_side_by_side_are_not_merged(self):
        d = make_detector()
        boxes = np.array([[0, 0, 100, 20], [0, 18, 100, 38], [0, 36, 100, 56]], np.float32)
        keep = d._nms(boxes, np.array([0.9, 0.8, 0.7], np.float32), None)
        keep = d._suppress_contained(boxes, keep, 0.8)
        self.assertEqual(len(keep), 3)


class _Fake:
    def __init__(self, dets, conf=0.35):
        self.dets = dets
        self.confidence_threshold = conf
        self.iou_threshold = 0.5

    def get_class_keys(self):
        return ["fingerling", "post_fingerling", "juvenile"]

    def detect(self, frame, preprocess=True, tiled=None):
        return [dict(d) for d in self.dets]


def det(b, cls="fish", conf=0.9):
    return {"bbox": b, "confidence": conf, "class_name": cls,
            "center": ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2)}


class TwoStageTests(unittest.TestCase):

    def test_counter_counts_grader_grades_unknown_when_unmatched(self):
        counter = _Fake([det([0, 0, 50, 20]), det([100, 100, 150, 120]), det([300, 300, 340, 315])])
        grader = _Fake([det([2, 1, 52, 21], "juvenile"), det([101, 99, 149, 121], "fingerling")])
        out = TwoStageDetector(counter, grader).detect(np.zeros((400, 400, 3), np.uint8))
        self.assertEqual(len(out), 3)  # counting is the counter's job
        stages = sorted(d["class_name"] for d in out)
        self.assertEqual(stages, ["fingerling", "juvenile", "unknown"])

    def test_one_grader_box_grades_only_one_fish(self):
        counter = _Fake([det([0, 0, 50, 20], conf=0.9), det([5, 0, 55, 20], conf=0.8)])
        grader = _Fake([det([0, 0, 52, 20], "fingerling")])
        out = TwoStageDetector(counter, grader).detect(np.zeros((100, 100, 3), np.uint8))
        self.assertEqual(sorted(d["class_name"] for d in out), ["fingerling", "unknown"])

    def test_without_grader_everything_is_unknown(self):
        counter = _Fake([det([0, 0, 50, 20]), det([60, 0, 110, 20])])
        out = TwoStageDetector(counter, None).detect(np.zeros((100, 200, 3), np.uint8))
        self.assertEqual([d["class_name"] for d in out], ["unknown", "unknown"])


if __name__ == "__main__":
    unittest.main()
