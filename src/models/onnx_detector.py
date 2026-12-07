"""
ONNX-Runtime Detector — production-grade, CPU-only inference.

Drop-in replacement for FingerlingDetector that requires only
onnxruntime (~150 MB) instead of PyTorch + Ultralytics (~1.8 GB).

Usage:
    detector = OnnxFingerlingDetector("models/best.onnx")
    detections = detector.detect(frame)   # same API as FingerlingDetector
"""

from __future__ import annotations

import ast
import os
import cv2
import numpy as np
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


CLASS_COLORS: Dict[str, Tuple[int, int, int]] = {
    "fingerling": (0, 255, 0),
    "post_fingerling": (255, 191, 0),
    "juvenile": (0, 140, 255),
    "unknown": (160, 160, 160),
}

_DEFAULT_CLASS_NAMES = ["fingerling", "post_fingerling", "juvenile"]


def _normalize_class_name(name: str) -> str:
    n = name.strip().lower().replace("-", "_").replace(" ", "_")
    if "juvenile" in n and ("post" in n or "pos" in n):
        return "post_fingerling"
    if "post" in n or "posfinger" in n:
        return "post_fingerling"
    if n == "juvenile" or n.startswith("juvenile_"):
        return "juvenile"
    if "fingerling" in n:
        return "fingerling"
    return n or "unknown"


def _display_name(key: str) -> str:
    mapping = {
        "fingerling": "Fingerling",
        "post_fingerling": "Post-Fingerling",
        "juvenile": "Juvenile",
    }
    return mapping.get(key, key.replace("_", " ").title())


class OnnxFingerlingDetector:
    """Lightweight ONNX-based detector — no PyTorch required at runtime."""

    def __init__(
        self,
        onnx_path: str = "models/best.onnx",
        confidence_threshold: float = 0.50,
        iou_threshold: float = 0.50,
        input_size: int = 640,
        class_names: Optional[List[str]] = None,
        num_threads: Optional[int] = None,
        size_consistency_enabled: bool = False,
        tiling_mode: str = "off",
        tile_size: int = 640,
        tile_overlap: float = 0.2,
        containment_threshold: float = 0.8,
        max_detections: int = 10000,
        clahe: bool = True,
        adaptive_min_fish_px: Optional[float] = None,
        adaptive_target_px: float = 50.0,
        adaptive_keep_whole_frac: Optional[float] = 0.5,
    ):
        """
        Args:
            tiling_mode: "off", "on", or "auto" (tile when the frame's long side is at
                least twice tile_size, i.e. when shrinking it to the network input
                would lose half the resolution of every fish).
            tile_size: tile edge in source pixels.
            tile_overlap: fraction of overlap between neighbouring tiles.
            containment_threshold: after merging tiles, drop a box when this share
                of it lies inside a higher-scoring box (fragments cut by tile edges).
            max_detections: upper bound on detections returned per frame.
            clahe: apply CLAHE contrast enhancement before inference. Use it only for
                models trained on CLAHE-like input: the original grader was, the
                robust counting model was trained on raw images and loses recall with it.
            adaptive_min_fish_px: makes "auto" tiling adaptive. The whole frame is
                detected first, and tiles are added only when the fish found are
                shorter than this (in network-input pixels). A
                model that already sees the fish well is not slowed down, or
                confused by fish shown far larger than it was trained on.
            adaptive_target_px: in adaptive mode the tile size is chosen so that the
                fish reach the network at about this length (the size the model
                learned), instead of a fixed tile_size that can magnify them too much.
            adaptive_keep_whole_frac: when adaptive tiling is used, keep from the
                whole-frame pass only boxes at least this fraction of the tile size
                (fish too big for a tile). Its small, loose boxes otherwise survive
                NMS next to the sharper tile boxes and over-count (measured: 8%).
        """
        self.confidence_threshold = confidence_threshold
        self.iou_threshold = iou_threshold
        self.input_size = input_size
        self.size_consistency_enabled = bool(size_consistency_enabled)
        self.tiling_mode = (tiling_mode or "off").lower()
        self.tile_size = int(tile_size)
        self.tile_overlap = float(tile_overlap)
        self.containment_threshold = float(containment_threshold)
        self.max_detections = int(max_detections)
        self.clahe = bool(clahe)
        self.adaptive_min_fish_px = float(adaptive_min_fish_px) if adaptive_min_fish_px else None
        self.adaptive_target_px = float(adaptive_target_px)
        self.adaptive_keep_whole_frac = adaptive_keep_whole_frac
        self.last_tiled = False  # whether the last detect() call used tiles
        self.class_names: List[str] = [
            _normalize_class_name(n) for n in (class_names or _DEFAULT_CLASS_NAMES)
        ]

        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise ImportError(
                "onnxruntime is not installed. "
                "Run: pip install onnxruntime"
            ) from exc

        path = Path(onnx_path)
        if not path.exists():
            raise FileNotFoundError(
                f"ONNX model not found: {path}\n"
                "Run scripts/convert_to_onnx.py to convert your .pt weights."
            )

        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if num_threads is None:
            resolved_threads = max(2, os.cpu_count() or 2)
        else:
            resolved_threads = max(1, int(num_threads))
        opts.intra_op_num_threads = resolved_threads
        self.num_threads = resolved_threads

        self.session = ort.InferenceSession(
            str(path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

        meta = self.session.get_modelmeta()
        custom_meta = meta.custom_metadata_map if meta else {}
        if "names" in custom_meta:
            try:
                names_dict = ast.literal_eval(custom_meta["names"])
                if isinstance(names_dict, dict):
                    self.class_names = [
                        _normalize_class_name(names_dict[k])
                        for k in sorted(names_dict)
                    ]
                elif isinstance(names_dict, list):
                    self.class_names = [_normalize_class_name(n) for n in names_dict]
            except Exception:
                pass

        inp = self.session.get_inputs()[0]
        self._input_name: str = inp.name
        # Model input size comes from the model itself when it is fixed.
        if isinstance(inp.shape[-1], int) and inp.shape[-1] > 0:
            self.input_size = int(inp.shape[-1])
        else:  # dynamic height/width (export with dynamic=True): use the training size
            try:
                self.input_size = int(ast.literal_eval(custom_meta.get("imgsz", "None"))[-1])
            except Exception:
                pass
        self.dynamic_batch = not isinstance(inp.shape[0], int)
        self.end2end = str(custom_meta.get("end2end", "False")).lower() == "true"
        print(f"ONNX model loaded: {path.name}  |  classes: {self.class_names}"
              f"  |  input {self.input_size}{'  |  dynamic batch' if self.dynamic_batch else ''}"
              f"{'  |  end2end' if self.end2end else ''}")

    def get_class_keys(self) -> List[str]:
        return list(self.class_names)

    def _apply_clahe(self, frame: np.ndarray) -> np.ndarray:
        """Apply LAB-space CLAHE before letterboxing so padding never skews tile histograms."""
        lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        return cv2.cvtColor(cv2.merge([clahe.apply(l), a, b]), cv2.COLOR_LAB2BGR)

    def _preprocess(
        self, frame: np.ndarray, apply_clahe: bool = True
    ) -> Tuple[np.ndarray, float, int, int]:
        if apply_clahe:
            frame = self._apply_clahe(frame)

        h, w = frame.shape[:2]
        scale = self.input_size / max(h, w)
        new_h, new_w = int(round(h * scale)), int(round(w * scale))
        resized = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_LINEAR)

        # Letterbox pad to square
        canvas = np.full((self.input_size, self.input_size, 3), 114, dtype=np.uint8)
        pad_top = (self.input_size - new_h) // 2
        pad_left = (self.input_size - new_w) // 2
        canvas[pad_top : pad_top + new_h, pad_left : pad_left + new_w] = resized

        blob = canvas[..., ::-1].astype(np.float32) / 255.0
        blob = np.transpose(blob, (2, 0, 1))[np.newaxis]  # NCHW
        return blob, scale, pad_top, pad_left

    def _nms(
        self,
        boxes: np.ndarray,
        scores: np.ndarray,
        class_ids: Optional[np.ndarray] = None,
    ) -> List[int]:
        # Class-aware NMS (matches Ultralytics default agnostic_nms=False)
        if class_ids is not None:
            offsets = class_ids.astype(np.float32)[:, None] * 7680.0
            nms_boxes = boxes + offsets
        else:
            nms_boxes = boxes

        x1, y1, x2, y2 = nms_boxes[:, 0], nms_boxes[:, 1], nms_boxes[:, 2], nms_boxes[:, 3]
        if len(scores) > 200:
            # Crowded scenes: OpenCV's C++ NMS is much faster than the Python loop.
            # Boxes are shifted to the origin first (class offsets make them huge).
            ox, oy = float(x1.min()), float(y1.min())
            rects = np.stack([x1 - ox, y1 - oy, x2 - x1, y2 - y1], axis=1).astype(np.float64)
            idx = cv2.dnn.NMSBoxes(rects.tolist(), scores.astype(float).tolist(), 0.0, self.iou_threshold)
            idx = np.array(idx).reshape(-1)
            return [int(i) for i in idx[np.argsort(-scores[idx], kind="stable")]]
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
        order = scores.argsort()[::-1]
        keep: List[int] = []
        while order.size > 0:
            i = order[0]
            keep.append(int(i))
            xx1 = np.maximum(x1[i], x1[order[1:]])
            yy1 = np.maximum(y1[i], y1[order[1:]])
            xx2 = np.minimum(x2[i], x2[order[1:]])
            yy2 = np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            iou = inter / (areas[i] + areas[order[1:]] - inter + 1e-9)
            order = order[1:][iou < self.iou_threshold]
        return keep

    # ── Raw inference ──────────────────────────────────────────────────────
    def _decode(self, pred: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """One image's raw output -> (boxes x1y1x2y2 in network pixels, scores, class ids)."""
        if self.end2end:
            # NMS-free export (e.g. YOLO26): (N, 6) = x1, y1, x2, y2, score, class
            if pred.shape[0] == 6 and pred.shape[1] != 6:
                pred = pred.T
            return pred[:, :4].astype(np.float32), pred[:, 4], pred[:, 5].astype(int)

        # Standard export: (4+nc, anchors) -> (anchors, 4+nc)
        if pred.shape[0] < pred.shape[1]:
            pred = pred.T
        cx, cy, bw, bh = pred[:, 0], pred[:, 1], pred[:, 2], pred[:, 3]
        boxes = np.stack([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2], axis=1)
        class_scores = pred[:, 4:]
        return boxes, class_scores.max(axis=1), class_scores.argmax(axis=1)

    def _predict_crops(self, crops: List[np.ndarray], apply_clahe: bool
                       ) -> List[Tuple[np.ndarray, np.ndarray, np.ndarray]]:
        """
        Run the network on several crops. Returns, per crop, candidate boxes in
        that crop's pixel coordinates (above the confidence threshold, before NMS).
        Crops are batched into one call when the model has a dynamic batch size.
        """
        preps = [self._preprocess(c, apply_clahe=apply_clahe) for c in crops]
        outs: List[np.ndarray] = []
        step = 8 if self.dynamic_batch else 1
        for i in range(0, len(preps), step):
            blob = np.concatenate([p[0] for p in preps[i:i + step]], axis=0)
            out = self.session.run(None, {self._input_name: blob})[0]
            outs.extend(out[j] for j in range(out.shape[0]))

        results = []
        for (_, scale, pad_top, pad_left), crop, pred in zip(preps, crops, outs):
            boxes, scores, cls = self._decode(pred)
            m = scores >= self.confidence_threshold
            boxes, scores, cls = boxes[m], scores[m], cls[m]
            h, w = crop.shape[:2]
            boxes = boxes.copy()
            boxes[:, [0, 2]] = np.clip((boxes[:, [0, 2]] - pad_left) / scale, 0, w)
            boxes[:, [1, 3]] = np.clip((boxes[:, [1, 3]] - pad_top) / scale, 0, h)
            results.append((boxes, scores, cls))
        return results

    def _tile_origins(self, h: int, w: int, t: Optional[int] = None) -> List[Tuple[int, int]]:
        t = int(t or self.tile_size)
        step = max(1, int(t * (1.0 - self.tile_overlap)))

        def starts(n):
            if n <= t:
                return [0]
            s = list(range(0, n - t + 1, step))
            if s[-1] + t < n:
                s.append(n - t)
            return s

        return [(y, x) for y in starts(h) for x in starts(w)]

    def should_tile(self, frame: np.ndarray, tiled: Any = None) -> bool:
        """tiled: True / False, or None / "auto" to follow tiling_mode / auto.

        In adaptive auto mode this says whether tiling is *possible* (large frame);
        detect() then decides from the fish sizes found on the whole frame.
        """
        if tiled is not None and tiled != "auto":
            return bool(tiled)
        mode = "auto" if tiled == "auto" else self.tiling_mode
        if mode == "on":
            return True
        if mode == "auto":
            return max(frame.shape[:2]) >= 2 * self.tile_size
        return False

    def _is_adaptive(self, tiled: Any) -> bool:
        mode = "auto" if tiled == "auto" else (self.tiling_mode if tiled is None else None)
        return mode == "auto" and bool(getattr(self, "adaptive_min_fish_px", None))

    def _adaptive_tile_size(self, frame: np.ndarray, part) -> Optional[int]:
        """Adaptive auto: None when the whole-frame pass is enough, else the tile size to use.

        Tiles are needed when the fish found on the whole frame are small at network
        scale. When none are found the image is not tiled: on empty scenes tiles
        only add false fish (measured), and fish small enough to be missed
        entirely on the whole frame still leave some detections to size from. The tile is then sized so the fish reach the
        network at about adaptive_target_px: tiles that are too small magnify the
        fish beyond what the model learned and it starts splitting them.
        """
        b, s, c = part
        if not len(b):
            return None
        keep = self._nms(b, s, c)
        length = float(np.median(np.maximum(b[keep, 2] - b[keep, 0], b[keep, 3] - b[keep, 1])))
        long_side = max(frame.shape[:2])
        if length * self.input_size / long_side >= self.adaptive_min_fish_px:
            return None
        t = int(round(self.input_size * length / self.adaptive_target_px))
        return int(np.clip(t, self.tile_size, max(self.tile_size, long_side // 2)))

    @staticmethod
    def _drop_fragments(boxes: np.ndarray, truncated: np.ndarray, thresh: float = 0.6) -> np.ndarray:
        """Mask of boxes to keep: a truncated box goes if most of it lies inside an untruncated one."""
        keep = np.ones(len(boxes), bool)
        whole = boxes[~truncated]
        if not len(whole):
            return keep
        t_idx = np.flatnonzero(truncated)
        for start in range(0, len(t_idx), 512):  # chunked: bounded memory with thousands of fish
            ids = t_idx[start:start + 512]
            t = boxes[ids]
            ix = np.maximum(0, np.minimum(t[:, None, 2], whole[None, :, 2]) - np.maximum(t[:, None, 0], whole[None, :, 0]))
            iy = np.maximum(0, np.minimum(t[:, None, 3], whole[None, :, 3]) - np.maximum(t[:, None, 1], whole[None, :, 1]))
            area = np.maximum((t[:, 2] - t[:, 0]) * (t[:, 3] - t[:, 1]), 1e-6)
            covered = (ix * iy / area[:, None]).max(axis=1) > thresh
            keep[ids[covered]] = False
        return keep

    @staticmethod
    def _suppress_contained(boxes: np.ndarray, order: List[int], thresh: float) -> List[int]:
        """Drop a box when most of it lies inside a higher-scoring kept box (tile-seam fragments)."""
        kept: List[int] = []
        for i in order:
            if kept:
                k = boxes[kept]
                b = boxes[i]
                ix = np.maximum(0, np.minimum(k[:, 2], b[2]) - np.maximum(k[:, 0], b[0]))
                iy = np.maximum(0, np.minimum(k[:, 3], b[3]) - np.maximum(k[:, 1], b[1]))
                area = max((b[2] - b[0]) * (b[3] - b[1]), 1e-6)
                if np.any(ix * iy / area > thresh):
                    continue
            kept.append(i)
        return kept

    def detect(self, frame: np.ndarray, preprocess: bool = True,
               tiled: Any = None, tile_size: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        Detect fish in a frame. tiled: True / False, or None / "auto" (see should_tile).
        tile_size overrides the configured tile size for this call.

        With tiling, the frame is also cut into overlapping tiles at native
        resolution, so small fish in large or crowded images keep enough pixels
        to be detected. Candidates from the whole frame and every tile are then
        merged with class-agnostic NMS plus removal of fragments that sit inside
        a fuller box (a fish cut by a tile edge).
        """
        orig_h, orig_w = frame.shape[:2]
        preprocess = bool(preprocess) and getattr(self, "clahe", True)
        use_tiles = self.should_tile(frame, tiled)
        whole, t = None, int(tile_size or self.tile_size)
        if use_tiles and self._is_adaptive(tiled):
            whole = self._predict_crops([frame], apply_clahe=preprocess)[0]
            t = self._adaptive_tile_size(frame, whole)
            use_tiles = t is not None
            frac = getattr(self, "adaptive_keep_whole_frac", None)
            if use_tiles and frac and len(whole[0]):
                # The tiles see the small fish better; from the shrunken whole frame keep
                # only fish too large for a tile, so loose low-res boxes don't double-count.
                wb, ws, wc = whole
                big = np.maximum(wb[:, 2] - wb[:, 0], wb[:, 3] - wb[:, 1]) >= frac * t
                whole = (wb[big], ws[big], wc[big])
        self.last_tiled = use_tiles
        self.last_tile_size = t if use_tiles else None
        if use_tiles:
            origins = self._tile_origins(orig_h, orig_w, t)
            tiles = [frame[y:y + t, x:x + t] for y, x in origins]
            crops = [frame] + tiles
            offsets = [(0, 0)] + origins
            if whole is None:
                parts = self._predict_crops(crops, apply_clahe=preprocess)
            else:  # adaptive: the whole frame was already run, add the tiles
                parts = [whole] + self._predict_crops(tiles, apply_clahe=preprocess)
            all_boxes, all_scores, all_cls, all_trunc = [], [], [], []
            for crop, (oy, ox), (b, s, c) in zip(crops, offsets, parts):
                if not len(b):
                    continue
                ch, cw = crop.shape[:2]
                m = 2.0  # px: a box this close to an interior tile edge was cut by it
                trunc = (((b[:, 0] <= m) & (ox > 0)) | ((b[:, 1] <= m) & (oy > 0))
                         | ((b[:, 2] >= cw - m) & (ox + cw < orig_w))
                         | ((b[:, 3] >= ch - m) & (oy + ch < orig_h)))
                all_boxes.append(b + np.array([ox, oy, ox, oy], dtype=np.float32))
                all_scores.append(s)
                all_cls.append(c)
                all_trunc.append(trunc)
            if not all_boxes:
                return []
            boxes_f = np.concatenate(all_boxes)
            scores_f = np.concatenate(all_scores)
            cls_ids_f = np.concatenate(all_cls)
            trunc_f = np.concatenate(all_trunc)
            # A fragment cut by a tile edge must not survive, or win, against the
            # complete fish seen by the whole frame or the neighbouring tile.
            valid = self._drop_fragments(boxes_f, trunc_f)
            boxes_f, scores_f, cls_ids_f = boxes_f[valid], scores_f[valid], cls_ids_f[valid]
            if not len(boxes_f):
                return []
            keep = self._nms(boxes_f, scores_f, None)  # agnostic: one fish, one box
            keep = self._suppress_contained(boxes_f, keep, self.containment_threshold)
        else:
            boxes_f, scores_f, cls_ids_f = (whole if whole is not None
                                            else self._predict_crops([frame], apply_clahe=preprocess)[0])
            if not len(boxes_f):
                return []
            keep = self._nms(boxes_f, scores_f, cls_ids_f)

        keep = keep[: self.max_detections]
        detections: List[Dict[str, Any]] = []

        for idx in keep:
            bx1, by1, bx2, by2 = boxes_f[idx]
            x1 = int(np.clip(bx1, 0, orig_w - 1))
            y1 = int(np.clip(by1, 0, orig_h - 1))
            x2 = int(np.clip(bx2, 0, orig_w))
            y2 = int(np.clip(by2, 0, orig_h))
            if x2 <= x1 or y2 <= y1:
                continue

            cls_id = int(cls_ids_f[idx])
            raw_name = (
                self.class_names[cls_id]
                if cls_id < len(self.class_names)
                else "unknown"
            )
            class_name = _normalize_class_name(raw_name)
            color = CLASS_COLORS.get(class_name, CLASS_COLORS["unknown"])

            cx_det = (x1 + x2) // 2
            cy_det = (y1 + y2) // 2
            w_det = x2 - x1
            h_det = y2 - y1

            detections.append(
                {
                    "bbox": [x1, y1, x2, y2],
                    "confidence": float(scores_f[idx]),
                    "class_id": cls_id,
                    "class_name": class_name,
                    "class_display_name": _display_name(class_name),
                    "class_color": color,
                    "center": (cx_det, cy_det),
                    "width": w_det,
                    "height": h_det,
                    "area": w_det * h_det,
                }
            )

        if self.size_consistency_enabled:
            return self._apply_size_consistency(detections, orig_h, orig_w)
        return detections

    def _apply_size_consistency(
        self,
        detections: List[Dict[str, Any]],
        orig_h: int,
        orig_w: int,
    ) -> List[Dict[str, Any]]:
        """
        Relative-size sanity check applied after YOLO inference.

        When the camera is far away every fish appears small in pixels, so
        YOLO may predict a class that matched that pixel scale in training
        (e.g. labelling a post-fingerling as "juvenile" because it resembles
        a juvenile-sized patch from closer footage).

        This check compares each detection's bounding-box area against:
          1. The median area of all detections in this frame (relative rank).
          2. Its fraction of the total frame area (absolute scale guard).

        Only predictions with confidence < 0.70 are adjusted — confident
        model predictions are never overridden.
        """
        if len(detections) < 2:
            return detections

        frame_area = float(orig_h * orig_w)
        areas = np.array([d["area"] for d in detections], dtype=float)
        median_area = float(np.median(areas))
        if median_area < 1:
            return detections

        for d in detections:
            if d["confidence"] >= 0.70:
                continue

            rel_to_median = d["area"] / median_area
            rel_to_frame  = d["area"] / frame_area
            cls = d["class_name"]
            new_cls: Optional[str] = None

            # Fish much smaller than its peers → unlikely to be juvenile
            if cls == "juvenile" and (rel_to_median < 0.35 or rel_to_frame < 0.003):
                new_cls = "post_fingerling"

            # Fish much larger than its peers → unlikely to be a fingerling
            elif cls == "fingerling" and rel_to_median > 3.5:
                new_cls = "post_fingerling"

            if new_cls:
                d["class_name"] = new_cls
                d["class_display_name"] = _display_name(new_cls)
                d["class_color"] = CLASS_COLORS.get(new_cls, CLASS_COLORS["unknown"])

        return detections


class TwoStageDetector:
    """
    Counting and grading kept apart.

    * `counter` finds fish. It can be a single-class model trained on varied
      backgrounds and crowded scenes (models/fish_counter.onnx), so counting
      does not depend on how well the scene matches one training setup.
    * `grader` is the original 3-class stage model (fingerling / post-fingerling
      / juvenile). Each counted fish takes the stage of the grader box it
      overlaps most (IoU >= match_iou). Fish the grader does not recognise are
      still counted, with stage "unknown".

    Grading by apparent size is only meaningful at the camera height used for
    the grader's training data, so it can be switched off (grader=None), in
    which case every fish is reported as "unknown" stage.
    """

    def __init__(self, counter: "OnnxFingerlingDetector", grader: Optional["OnnxFingerlingDetector"],
                 match_iou: float = 0.3):
        self.counter = counter
        self.grader = grader
        self.match_iou = match_iou
        self.confidence_threshold = counter.confidence_threshold
        self.iou_threshold = counter.iou_threshold

    def get_class_keys(self) -> List[str]:
        return self.grader.get_class_keys() if self.grader else list(_DEFAULT_CLASS_NAMES)

    def detect(self, frame: np.ndarray, preprocess: bool = True,
               tiled: Optional[bool] = None) -> List[Dict[str, Any]]:
        fish = self.counter.detect(frame, preprocess=preprocess, tiled=tiled)
        # The grader follows the counter's tiling decision and tile size (adaptive auto
        # decides per image), so it sees the fish at the same scale and costs no more tiles.
        tiled = getattr(self.counter, "last_tiled", tiled)
        t = getattr(self.counter, "last_tile_size", None) if tiled is True else None
        kw = {"tile_size": t} if t else {}
        graded = (self.grader.detect(frame, preprocess=preprocess, tiled=tiled, **kw)
                  if self.grader and fish else [])
        gboxes = np.array([g["bbox"] for g in graded], dtype=float).reshape(-1, 4)
        used = np.zeros(len(graded), bool)
        for d in sorted(fish, key=lambda d: -d["confidence"]):
            stage = "unknown"
            if len(graded):
                b = d["bbox"]
                ix = np.maximum(0, np.minimum(gboxes[:, 2], b[2]) - np.maximum(gboxes[:, 0], b[0]))
                iy = np.maximum(0, np.minimum(gboxes[:, 3], b[3]) - np.maximum(gboxes[:, 1], b[1]))
                inter = ix * iy
                union = ((b[2] - b[0]) * (b[3] - b[1])
                         + (gboxes[:, 2] - gboxes[:, 0]) * (gboxes[:, 3] - gboxes[:, 1]) - inter)
                iou = np.where(used, 0.0, inter / np.maximum(union, 1e-9))
                j = int(np.argmax(iou))
                if iou[j] >= self.match_iou:
                    used[j] = True
                    stage = graded[j]["class_name"]
            d["class_name"] = stage
            d["class_display_name"] = _display_name(stage)
            d["class_color"] = CLASS_COLORS.get(stage, CLASS_COLORS["unknown"])
        return fish


class _FallbackDetector:
    """Zero-PyTorch OpenCV MOG2 fallback used only when model weights cannot be loaded."""

    def __init__(self, min_area: int = 100, max_area: int = 10000):
        self.min_area = min_area
        self.max_area = max_area
        self.confidence_threshold = 0.0
        self.iou_threshold = 0.0
        self.bg_subtractor = cv2.createBackgroundSubtractorMOG2(
            history=500, varThreshold=16, detectShadows=True
        )

    def get_class_keys(self) -> List[str]:
        return list(_DEFAULT_CLASS_NAMES)

    def detect(self, frame: np.ndarray, preprocess: bool = True) -> List[Dict[str, Any]]:
        fg_mask = self.bg_subtractor.apply(frame)
        fg_mask[fg_mask == 127] = 0
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel)
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        detections: List[Dict[str, Any]] = []
        for contour in contours:
            area = cv2.contourArea(contour)
            if self.min_area < area < self.max_area:
                x, y, w, h = cv2.boundingRect(contour)
                aspect_ratio = max(w, h) / (min(w, h) + 1e-6)
                if 1.5 < aspect_ratio < 6.0:
                    detections.append({
                        "bbox": [x, y, x + w, y + h],
                        "confidence": 0.7,
                        "class_id": 0,
                        "class_name": "fingerling",
                        "class_display_name": "Fingerling",
                        "class_color": CLASS_COLORS["fingerling"],
                        "center": (x + w // 2, y + h // 2),
                        "width": w,
                        "height": h,
                        "area": w * h,
                    })
        return detections
