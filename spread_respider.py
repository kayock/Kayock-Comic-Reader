#!/usr/bin/env python3
"""Double-page spread helpers for Kayock Comic Reader.

Wraps the existing per-page spider pipeline. Does not implement a
second detector. Crop views are temporary processing aids only.
"""

from __future__ import annotations

import copy
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


OVERLAP_RATIO = 0.03

# Conservative automatic-fallback heuristic: landscape-ish pages only.
# Forced "Respider as Spread" ignores this.
SPREAD_ASPECT_MIN = 1.15


Box = List[int]
CropRect = Tuple[int, int, int, int]


def spread_crop_rects(
    width: int,
    height: int,
) -> Tuple[CropRect, CropRect, Dict[str, Any]]:
    """Return LEFT/RIGHT overlapping crop boxes for a full-resolution page."""

    if width < 2 or height < 1:
        raise ValueError(
            f"Invalid page dimensions for spread crop: {width}x{height}"
        )

    mid = width // 2
    overlap = int(round(width * OVERLAP_RATIO))

    left: CropRect = (
        0,
        0,
        mid + overlap,
        height,
    )

    right: CropRect = (
        mid - overlap,
        0,
        width,
        height,
    )

    # Clamp in case of tiny widths.
    left = (
        max(0, left[0]),
        max(0, left[1]),
        min(width, max(left[0] + 1, left[2])),
        min(height, max(left[1] + 1, left[3])),
    )

    right = (
        max(0, right[0]),
        max(0, right[1]),
        min(width, max(right[0] + 1, right[2])),
        min(height, max(right[1] + 1, right[3])),
    )

    meta = {
        "original_width": width,
        "original_height": height,
        "mid": mid,
        "overlap": overlap,
        "left_crop": {
            "x0": left[0],
            "y0": left[1],
            "x1": left[2],
            "y1": left[3],
        },
        "right_crop": {
            "x0": right[0],
            "y0": right[1],
            "x1": right[2],
            "y1": right[3],
        },
    }

    return left, right, meta


def is_plausible_spread(
    width: int,
    height: int,
) -> bool:
    """Conservative dimension/aspect check for automatic spread fallback."""

    if width < 2 or height < 1:
        return False

    aspect = width / float(height)

    return aspect >= SPREAD_ASPECT_MIN


def iou(a: Sequence[float], b: Sequence[float]) -> float:
    """Intersection-over-union for axis-aligned boxes [x1,y1,x2,y2]."""

    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)

    width = max(0.0, ix2 - ix1)
    height = max(0.0, iy2 - iy1)
    intersection = width * height

    if not intersection:
        return 0.0

    area_a = max(1.0, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1.0, (bx2 - bx1) * (by2 - by1))

    return intersection / float(area_a + area_b - intersection)


def normalize_text(text: Any) -> str:
    if text is None:
        return ""

    cleaned = str(text).strip().lower()
    cleaned = " ".join(cleaned.split())
    return cleaned


def _offset_box(box: Optional[Sequence[float]], dx: int) -> Optional[List[float]]:
    if box is None:
        return None

    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return list(box) if isinstance(box, (list, tuple)) else box

    x1, y1, x2, y2 = box
    return [x1 + dx, y1, x2 + dx, y2]


def offset_page_geometry(
    result: Dict[str, Any],
    x_offset: int,
) -> Dict[str, Any]:
    """Shift crop-local page-space X coordinates into full-page space.

    Relative boxes (bbox_in_panel, bbox_in_object) are unchanged.
    """

    shifted = copy.deepcopy(result)

    if not x_offset:
        return shifted

    for panel in shifted.get("panels", []):
        if "bbox" in panel:
            panel["bbox"] = _offset_box(panel["bbox"], x_offset)

        for obj in panel.get("objects", []):
            # bbox_in_panel stays relative to the (already shifted) panel.
            for line in obj.get("lines", []):
                if "bbox_on_page" in line:
                    line["bbox_on_page"] = _offset_box(
                        line["bbox_on_page"],
                        x_offset,
                    )

    return shifted


def object_page_bbox(
    panel: Dict[str, Any],
    obj: Dict[str, Any],
) -> Optional[Box]:
    panel_box = panel.get("bbox")
    object_box = obj.get("bbox_in_panel")

    if (
        not isinstance(panel_box, (list, tuple))
        or len(panel_box) != 4
        or not isinstance(object_box, (list, tuple))
        or len(object_box) != 4
    ):
        # Fall back to union of line page boxes when present.
        xs: List[float] = []
        ys: List[float] = []

        for line in obj.get("lines", []):
            box = line.get("bbox_on_page")
            if (
                isinstance(box, (list, tuple))
                and len(box) == 4
            ):
                xs.extend([box[0], box[2]])
                ys.extend([box[1], box[3]])

        if not xs:
            return None

        return [
            int(min(xs)),
            int(min(ys)),
            int(max(xs)),
            int(max(ys)),
        ]

    return [
        int(panel_box[0] + object_box[0]),
        int(panel_box[1] + object_box[1]),
        int(panel_box[0] + object_box[2]),
        int(panel_box[1] + object_box[3]),
    ]


def detection_completeness(obj: Dict[str, Any]) -> Tuple[int, int, int]:
    """Higher tuple sorts as the more complete detection."""

    text = str(obj.get("text") or "").strip()
    lines = obj.get("lines") or []
    nonempty_lines = sum(
        1
        for line in lines
        if str(line.get("final_text") or "").strip()
    )

    return (
        len(text),
        nonempty_lines,
        len(lines),
    )


def is_duplicate_detection(
    panel_a: Dict[str, Any],
    obj_a: Dict[str, Any],
    panel_b: Dict[str, Any],
    obj_b: Dict[str, Any],
    *,
    high_iou: float = 0.85,
    text_iou: float = 0.30,
) -> bool:
    """Conservative duplicate check for overlap-zone double detections."""

    box_a = object_page_bbox(panel_a, obj_a)
    box_b = object_page_bbox(panel_b, obj_b)

    if box_a is None or box_b is None:
        return False

    overlap = iou(box_a, box_b)

    if overlap >= high_iou:
        return True

    text_a = normalize_text(obj_a.get("text"))
    text_b = normalize_text(obj_b.get("text"))

    if text_a and text_a == text_b and overlap >= text_iou:
        return True

    return False


def count_text_objects(result: Dict[str, Any]) -> int:
    count = 0

    for panel in result.get("panels", []):
        for obj in panel.get("objects", []):
            if str(obj.get("text") or "").strip():
                count += 1

    return count


def _reading_key(panel: Dict[str, Any], obj: Dict[str, Any]):
    box = object_page_bbox(panel, obj)

    if box is None:
        pb = panel.get("bbox") or [0, 0, 0, 0]
        return (pb[1], pb[0])

    return (box[1], box[0])


def rebuild_dialogue(
    panels: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    order = 0

    indexed = []

    for panel in panels:
        for obj in panel.get("objects", []):
            text = str(obj.get("text") or "").strip()
            if not text:
                continue
            indexed.append((panel, obj, text))

    indexed.sort(key=lambda row: _reading_key(row[0], row[1]))

    for panel, obj, text in indexed:
        order += 1
        items.append(
            {
                "reader_order": order,
                "panel_id": panel.get("panel_id"),
                "role": obj.get("role"),
                "text": text,
            }
        )

    return items


def renumber_panels(panels: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    renumbered = []

    for panel_number, panel in enumerate(panels, 1):
        panel = copy.deepcopy(panel)
        panel_id = f"P{panel_number:02d}"
        panel["panel_id"] = panel_id

        objects = []

        for object_number, obj in enumerate(
            panel.get("objects", []),
            1,
        ):
            obj = copy.deepcopy(obj)
            obj["object_id"] = f"O{object_number:02d}"

            lines = []

            for line_number, line in enumerate(
                obj.get("lines", []),
                1,
            ):
                line = copy.deepcopy(line)
                line["line_id"] = f"L{line_number:02d}"
                lines.append(line)

            obj["lines"] = lines
            objects.append(obj)

        panel["objects"] = objects
        renumbered.append(panel)

    return renumbered


def merge_spread_results(
    left_result: Dict[str, Any],
    right_result: Dict[str, Any],
    provenance: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge LEFT + RIGHT page results; dedupe overlap conservatively."""

    left_panels = copy.deepcopy(left_result.get("panels") or [])
    right_panels = copy.deepcopy(right_result.get("panels") or [])

    kept: List[Dict[str, Any]] = copy.deepcopy(left_panels)
    deduplicated = 0

    for right_panel in right_panels:
        surviving_objects = []

        for right_obj in right_panel.get("objects", []):
            duplicate_of = None

            for kept_panel in kept:
                for kept_idx, kept_obj in enumerate(
                    kept_panel.get("objects", [])
                ):
                    if is_duplicate_detection(
                        kept_panel,
                        kept_obj,
                        right_panel,
                        right_obj,
                    ):
                        duplicate_of = (kept_panel, kept_idx, kept_obj)
                        break

                if duplicate_of is not None:
                    break

            if duplicate_of is None:
                surviving_objects.append(copy.deepcopy(right_obj))
                continue

            kept_panel, kept_idx, kept_obj = duplicate_of
            deduplicated += 1

            if detection_completeness(right_obj) > detection_completeness(
                kept_obj
            ):
                # Prefer the more complete detection; place it in the
                # already-kept panel slot so panel geometry stays stable.
                replacement = copy.deepcopy(right_obj)
                kept_panel["objects"][kept_idx] = replacement

        if surviving_objects:
            panel_copy = copy.deepcopy(right_panel)
            panel_copy["objects"] = surviving_objects
            kept.append(panel_copy)

    # Drop panels that lost every object and had no memory-only value
    # only when they are empty shells from the right side merge path.
    # Keep empty panels from an empty-but-valid half? Prefer dropping
    # truly empty panels to avoid noise.
    nonempty_panels = [
        panel
        for panel in kept
        if panel.get("objects")
        or str(panel.get("memory") or "").strip()
    ]

    if not nonempty_panels and kept:
        nonempty_panels = kept

    panels = renumber_panels(nonempty_panels)
    dialogue = rebuild_dialogue(panels)

    left_count = count_text_objects(left_result)
    right_count = count_text_objects(right_result)
    merged_count = count_text_objects({"panels": panels})

    result: Dict[str, Any] = {
        "reader_engine": (
            left_result.get("reader_engine")
            or right_result.get("reader_engine")
        ),
        "source_sha256": left_result.get("source_sha256")
        or right_result.get("source_sha256"),
        "page_number": left_result.get("page_number")
        or right_result.get("page_number"),
        "filename": left_result.get("filename")
        or right_result.get("filename"),
        "page_memory": (
            left_result.get("page_memory")
            or right_result.get("page_memory")
            or ""
        ),
        "page_model_raw": {
            "left": left_result.get("page_model_raw"),
            "right": right_result.get("page_model_raw"),
        },
        "panels": panels,
        "dialogue": dialogue,
        "spread": {
            "processing_mode": "spread",
            "left_count": left_count,
            "right_count": right_count,
            "merged_count": merged_count,
            "deduplicated_count": deduplicated,
        },
    }

    if provenance:
        result["spread"].update(provenance)

    return result


def run_spread_processing(
    page_image,
    *,
    process_half: Callable[..., Dict[str, Any]],
    left_source_name: str = "left.jpg",
    right_source_name: str = "right.jpg",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Crop, run each half through process_half, remap, and merge.

    process_half(crop_image, side_name) must return a normal page result
    dict. An empty half (zero detections) is a successful result.
    """

    width, height = page_image.size
    left_box, right_box, geo = spread_crop_rects(width, height)

    left_crop = page_image.crop(left_box)
    right_crop = page_image.crop(right_box)

    left_result = process_half(left_crop, "left", left_source_name)
    right_result = process_half(right_crop, "right", right_source_name)

    # Empty halves are valid successes — process_half must not treat
    # zero detections as failure.
    right_shifted = offset_page_geometry(
        right_result,
        right_box[0],
    )

    provenance = {
        "processing_mode": "spread",
        "original_width": width,
        "original_height": height,
        "left_crop": geo["left_crop"],
        "right_crop": geo["right_crop"],
        "mid": geo["mid"],
        "overlap": geo["overlap"],
    }

    merged = merge_spread_results(
        left_result,
        right_shifted,
        provenance,
    )

    return merged, provenance
