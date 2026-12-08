#!/usr/bin/env python3

from pathlib import Path
from io import BytesIO
from collections import Counter

import base64
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import time
import urllib.request

from PIL import Image, ImageOps


ENGINE = "qwen3-vl-8b-hierarchical-spider-v1"

# Vision endpoint is provided by comic_vl_backend / comic_vl_config.
# Defaults target a dedicated localhost VL server, NOT Cursor/Cline :8001.
API = "http://127.0.0.1:8011/v1/chat/completions"
MODELS_API = "http://127.0.0.1:8011/v1/models"


SOURCE = None
OUT = None
PAGES_OUT = None


IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}


def configure(source_dir, output_dir):
    """Set module-level paths used by the page pipeline."""

    global SOURCE, OUT, PAGES_OUT

    SOURCE = Path(source_dir).resolve()
    OUT = Path(output_dir).resolve()
    PAGES_OUT = OUT / "pages"

    PAGES_OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    return SOURCE, OUT, PAGES_OUT


def parse_args(argv=None):

    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Kayock Qwen hierarchical comic spider"
        )
    )

    parser.add_argument(
        "source_dir",
        help="Directory of full-resolution page images",
    )

    parser.add_argument(
        "output_dir",
        help="Spider output directory (contains pages/)",
    )

    parser.add_argument(
        "--page",
        type=int,
        default=None,
        help=(
            "Process only this 1-based page number"
        ),
    )

    parser.add_argument(
        "--mode",
        choices=("normal", "spread", "auto"),
        default="auto",
        help=(
            "normal: existing single-page path; "
            "spread: forced overlapping halves; "
            "auto: normal then spread fallback"
        ),
    )

    parser.add_argument(
        "--traffic-light-smoke",
        action="store_true",
        help=(
            "Acquire/release GPU Traffic Light for the "
            "selected page scope without VL processing"
        ),
    )

    parser.add_argument(
        "--reader-engine",
        choices=("deterministic", "hybrid", "qwen"),
        default="qwen",
        help=(
            "Experimental engine switch. Default remains "
            "current Qwen hierarchical spider. "
            "hybrid is research-only and does not change "
            "production default behavior."
        ),
    )

    return parser.parse_args(argv)


def natural_key(value):

    return [
        int(part)
        if part.isdigit()
        else part.lower()

        for part in re.split(
            r"(\d+)",
            str(value),
        )
    ]


def page_hash(path):

    digest = hashlib.sha256()

    with path.open("rb") as source:

        for chunk in iter(
            lambda: source.read(
                1024 * 1024
            ),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def api_ready():
    """True when the configured Comic Reader VL endpoint is ready."""

    try:
        from comic_vl_backend import (
            apply_spider_endpoints,
            probe_endpoint,
        )

        apply_spider_endpoints(
            sys.modules[__name__]
        )
        status = probe_endpoint()
        return status.state == "ready"

    except Exception:
        return False


def ensure_qwen():
    """Ensure Comic Reader's isolated VL backend is ready.

    Does not load, unload, or replace the Cursor/Cline text model on :8001.
    """

    from comic_vl_backend import (
        apply_spider_endpoints,
        ensure_vision_backend,
    )

    config = apply_spider_endpoints(
        sys.modules[__name__]
    )

    print(
        "Comic Reader VL backend: "
        f"mode={config.mode} "
        f"endpoint={config.base_url} "
        f"expected={config.model_identity}",
        flush=True,
    )

    status = ensure_vision_backend(config)

    print(
        "Comic Reader VL ready: "
        f"{status.actual_model}",
        flush=True,
    )


def image_url(image):

    buffer = BytesIO()

    if image.mode != "RGB":
        image = image.convert(
            "RGB"
        )

    image.save(
        buffer,
        format="JPEG",
        quality=95,
    )

    return (
        "data:image/jpeg;base64,"
        + base64.b64encode(
            buffer.getvalue()
        ).decode()
    )


def parse_json(text):

    cleaned = text.strip()

    cleaned = re.sub(
        r"^```(?:json)?\s*",
        "",
        cleaned,
        flags=re.I,
    )

    cleaned = re.sub(
        r"\s*```$",
        "",
        cleaned,
    )

    try:
        return json.loads(
            cleaned
        )

    except Exception:
        pass

    for left, right in (
        ("{", "}"),
        ("[", "]"),
    ):

        start = cleaned.find(
            left
        )

        end = cleaned.rfind(
            right
        )

        if (
            start >= 0
            and end > start
        ):

            try:
                return json.loads(
                    cleaned[
                        start:end + 1
                    ]
                )

            except Exception:
                pass

    raise RuntimeError(
        "Qwen returned non-JSON output: "
        + repr(
            text[:400]
        )
    )


def qwen(
    image,
    prompt,
    max_tokens=1200,
):

    last_error = None
    last_content = ""

    for attempt in range(3):

        effective_prompt = prompt

        if attempt > 0:

            effective_prompt += """

CRITICAL JSON RECOVERY RULES:

Your previous answer could not be parsed as JSON.

Return ONLY the JSON structure requested above.

- No markdown.
- No explanation before or after JSON.
- Keep descriptive strings concise.
- Do not repeat words or phrases merely to fill the response.
- If uncertain, use an empty string or empty array rather than rambling.
- Close every quote, bracket, and brace.
"""

        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": effective_prompt,
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url":
                                    image_url(
                                        image
                                    )
                            },
                        },
                    ],
                }
            ],

            "temperature": 0,

            "max_tokens": (
                max_tokens
                if attempt == 0
                else min(
                    2000,
                    max(
                        240,
                        int(
                            max_tokens
                            * 1.5
                        ),
                    ),
                )
            ),

            "stream": False,
        }

        try:

            request = (
                urllib.request.Request(
                    API,
                    data=json.dumps(
                        payload
                    ).encode(),
                    headers={
                        "Content-Type":
                            "application/json"
                    },
                    method="POST",
                )
            )

            started = time.time()

            with urllib.request.urlopen(
                request,
                timeout=1800,
            ) as response:

                body = json.load(
                    response
                )

            content = (
                body[
                    "choices"
                ][0][
                    "message"
                ][
                    "content"
                ].strip()
            )

            last_content = content

            print(
                "Qwen: "
                f"{time.time() - started:.1f}s",
                flush=True,
            )

            try:

                return (
                    parse_json(
                        content
                    ),
                    content,
                )

            except Exception as exc:

                last_error = exc

                print(
                    "Qwen JSON parse failed; "
                    f"compact retry "
                    f"{attempt + 1}/3",
                    flush=True,
                )

                continue

        except Exception as exc:

            last_error = exc

            print(
                "Qwen request error; "
                f"retry {attempt + 1}/3: "
                f"{exc}",
                flush=True,
            )

            ensure_qwen()

            time.sleep(2)

    raise RuntimeError(
        "Qwen request failed after "
        "JSON recovery retries: "
        f"{last_error}; "
        "last output="
        + repr(
            last_content[:400]
        )
    )


def clamp(value):

    return max(
        0.0,
        min(
            1000.0,
            float(value),
        ),
    )


def to_px(
    box,
    width,
    height,
):

    if (
        not isinstance(
            box,
            (list, tuple),
        )
        or len(box) != 4
    ):
        raise ValueError(
            f"Bad bbox: {box!r}"
        )

    x1, y1, x2, y2 = [
        clamp(value)
        for value in box
    ]

    if x2 < x1:
        x1, x2 = x2, x1

    if y2 < y1:
        y1, y2 = y2, y1

    result = [
        int(
            round(
                x1 * width
                / 1000.0
            )
        ),
        int(
            round(
                y1 * height
                / 1000.0
            )
        ),
        int(
            round(
                x2 * width
                / 1000.0
            )
        ),
        int(
            round(
                y2 * height
                / 1000.0
            )
        ),
    ]

    result[0] = max(
        0,
        min(
            width - 1,
            result[0],
        ),
    )

    result[1] = max(
        0,
        min(
            height - 1,
            result[1],
        ),
    )

    result[2] = max(
        result[0] + 1,
        min(
            width,
            result[2],
        ),
    )

    result[3] = max(
        result[1] + 1,
        min(
            height,
            result[3],
        ),
    )

    return result


def pad_box(
    box,
    width,
    height,
    pad,
):

    x1, y1, x2, y2 = box

    return [
        max(
            0,
            x1 - pad,
        ),
        max(
            0,
            y1 - pad,
        ),
        min(
            width,
            x2 + pad,
        ),
        min(
            height,
            y2 + pad,
        ),
    ]


def iou(a, b):

    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b

    ix1 = max(
        ax1,
        bx1,
    )

    iy1 = max(
        ay1,
        by1,
    )

    ix2 = min(
        ax2,
        bx2,
    )

    iy2 = min(
        ay2,
        by2,
    )

    width = max(
        0,
        ix2 - ix1,
    )

    height = max(
        0,
        iy2 - iy1,
    )

    intersection = (
        width
        * height
    )

    if not intersection:
        return 0.0

    area_a = max(
        1,
        (ax2 - ax1)
        * (ay2 - ay1),
    )

    area_b = max(
        1,
        (bx2 - bx1)
        * (by2 - by1),
    )

    return (
        intersection
        / float(
            area_a
            + area_b
            - intersection
        )
    )


def page_plan(image):

    prompt = """
You are the visual foreman for a comic reader.

Inspect the COMPLETE comic page.

Briefly describe the page layout and action in "memory".
Keep memory under 60 words.

Identify the comic panels or major reading regions.

If this is a cover, recap, credits page, title page, legal page,
or other text-heavy non-panel page, do NOT invent comic panels.
Return one major reading region covering the page, or only a few
genuinely distinct major regions.

Return panels in NATURAL READING ORDER.

Do NOT transcribe any text.

All bboxes are [x1,y1,x2,y2] normalized from 0 to 1000
relative to THIS image.

Return ONLY JSON:

{
  "memory":"compact page memory",
  "panels":[
    {"bbox_1000":[0,0,1000,1000]}
  ]
}
"""

    data, raw = qwen(
        image,
        prompt,
        1200,
    )

    panels = (
        data.get(
            "panels",
            [],
        )
        if isinstance(
            data,
            dict,
        )
        else []
    )

    if not panels:

        panels = [
            {
                "bbox_1000":
                    [
                        0,
                        0,
                        1000,
                        1000,
                    ]
            }
        ]

    memory = str(
        data.get(
            "memory",
            "",
        )
    )[:1600]

    return (
        memory,
        panels,
        raw,
    )


def object_prompt(
    page_memory,
    panel_memory="",
):

    return f"""
You are zoomed into one comic panel or a closer tile of a panel.

Carried page memory:
{page_memory[:1200]}

Carried panel memory:
{panel_memory[:1200]}

Find EVERY visible text-bearing object in this image.

Valid roles include:
SPEECH
CAPTION
SFX
DISPLAY

Artwork is not text.

It is completely valid to return zero objects.

Do NOT transcribe the lettering.

Return objects in natural reading order.

All bboxes are normalized 0..1000 relative to THIS image.

Return ONLY JSON:

{{
  "memory":"compact local visual memory",
  "objects":[
    {{
      "role":"SPEECH",
      "bbox_1000":[0,0,1000,1000]
    }}
  ]
}}
"""


def panel_views(
    panel_image,
):

    width, height = (
        panel_image.size
    )

    views = [
        (
            panel_image,
            0,
            0,
            "full",
        )
    ]

    ratio = max(
        width
        / max(
            height,
            1,
        ),
        height
        / max(
            width,
            1,
        ),
    )

    if (
        ratio <= 2.6
        and
        max(
            width,
            height,
        )
        <= 1800
    ):
        return views

    if height >= width:

        span = min(
            height,
            max(
                700,
                int(
                    width
                    * 1.65
                ),
            ),
        )

        step = max(
            1,
            int(
                span
                * 0.70
            ),
        )

        starts = list(
            range(
                0,
                max(
                    1,
                    height
                    - span
                    + 1,
                ),
                step,
            )
        )

        if (
            not starts
            or
            starts[-1]
            != height - span
        ):
            starts.append(
                max(
                    0,
                    height - span,
                )
            )

        for number, y in enumerate(
            sorted(
                set(
                    starts
                )
            ),
            1,
        ):

            views.append(
                (
                    panel_image.crop(
                        (
                            0,
                            y,
                            width,
                            y + span,
                        )
                    ),
                    0,
                    y,
                    f"tile{number}",
                )
            )

    else:

        span = min(
            width,
            max(
                700,
                int(
                    height
                    * 1.65
                ),
            ),
        )

        step = max(
            1,
            int(
                span
                * 0.70
            ),
        )

        starts = list(
            range(
                0,
                max(
                    1,
                    width
                    - span
                    + 1,
                ),
                step,
            )
        )

        if (
            not starts
            or
            starts[-1]
            != width - span
        ):
            starts.append(
                max(
                    0,
                    width - span,
                )
            )

        for number, x in enumerate(
            sorted(
                set(
                    starts
                )
            ),
            1,
        ):

            views.append(
                (
                    panel_image.crop(
                        (
                            x,
                            0,
                            x + span,
                            height,
                        )
                    ),
                    x,
                    0,
                    f"tile{number}",
                )
            )

    return views


def collect_objects(
    panel_image,
    page_memory,
):

    panel_width, panel_height = (
        panel_image.size
    )

    objects = []
    panel_memory = ""

    views = panel_views(
        panel_image
    )

    for (
        view_image,
        offset_x,
        offset_y,
        label,
    ) in views:

        data, _ = qwen(
            view_image,
            object_prompt(
                page_memory,
                panel_memory,
            ),
            1000,
        )

        local_memory = (
            str(
                data.get(
                    "memory",
                    "",
                )
            )
            if isinstance(
                data,
                dict,
            )
            else ""
        )

        if label == "full":

            panel_memory = (
                local_memory[
                    :1600
                ]
            )

        candidates = (
            data.get(
                "objects",
                [],
            )
            if isinstance(
                data,
                dict,
            )
            else []
        )

        for obj in candidates:

            try:

                box = to_px(
                    obj.get(
                        "bbox_1000"
                    ),
                    view_image.width,
                    view_image.height,
                )

            except Exception:
                continue

            mapped = [
                box[0]
                + offset_x,

                box[1]
                + offset_y,

                box[2]
                + offset_x,

                box[3]
                + offset_y,
            ]

            mapped[0] = max(
                0,
                min(
                    panel_width - 1,
                    mapped[0],
                ),
            )

            mapped[1] = max(
                0,
                min(
                    panel_height - 1,
                    mapped[1],
                ),
            )

            mapped[2] = max(
                mapped[0] + 1,
                min(
                    panel_width,
                    mapped[2],
                ),
            )

            mapped[3] = max(
                mapped[1] + 1,
                min(
                    panel_height,
                    mapped[3],
                ),
            )

            duplicate = any(
                iou(
                    mapped,
                    previous[
                        "box"
                    ],
                )
                >= 0.45

                for previous
                in objects
            )

            if duplicate:
                continue

            objects.append(
                {
                    "role":
                        str(
                            obj.get(
                                "role",
                                "TEXT",
                            )
                        ).upper(),

                    "box":
                        mapped,

                    "view":
                        label,
                }
            )

    if len(views) > 1:

        objects.sort(
            key=lambda obj: (
                (
                    obj["box"][1]
                    + obj["box"][3]
                )
                / 2,

                (
                    obj["box"][0]
                    + obj["box"][2]
                )
                / 2,
            )
        )

    return (
        panel_memory,
        objects,
    )


def line_boxes(
    object_image,
    page_memory,
    panel_memory,
    role,
):

    prompt = f"""
This crop is one comic text-bearing object.

Role:
{role}

Carried page memory:
{page_memory[:1000]}

Carried panel memory:
{panel_memory[:1000]}

Locate EVERY PHYSICAL LINE of lettering in this object.

Requirements:
- One tight bbox per physical row of lettering.
- Do not merge neighboring rows.
- Include short first or final rows.
- Pay special attention to the BOTTOM of the object.
- Do NOT transcribe any words.
- Return lines from top to bottom.
- Internally verify that the topmost and bottommost visible text rows are included.

All bboxes are normalized 0..1000 relative to THIS crop.

Return ONLY JSON:

{{
  "lines":[
    {{"bbox_1000":[0,0,1000,1000]}}
  ]
}}
"""

    first_data, first_raw = qwen(
        object_image,
        prompt,
        700,
    )

    audit_prompt = f"""
Independently audit this same comic text object for PHYSICAL TEXT LINES.

A first visual pass reported {len(first_data.get("lines", [])) if isinstance(first_data, dict) else 0} rows.

Do not assume that count is correct.

Re-scan the ENTIRE object from top to bottom and return the COMPLETE set
of physical lettering rows.

Especially check whether a short final line near the bottom was missed.

Do NOT transcribe any words.
Do NOT merge neighboring rows.
Return one tight bbox per physical row, top to bottom.

All bboxes are normalized 0..1000 relative to THIS crop.

Return ONLY JSON:

{{
  "lines":[
    {{"bbox_1000":[0,0,1000,1000]}}
  ]
}}
"""

    audit_data, audit_raw = qwen(
        object_image,
        audit_prompt,
        700,
    )

    def decode(data):
        result = []

        candidates = (
            data.get("lines", [])
            if isinstance(data, dict)
            else []
        )

        for item in candidates:
            try:
                result.append(
                    to_px(
                        item.get("bbox_1000"),
                        object_image.width,
                        object_image.height,
                    )
                )
            except Exception:
                pass

        return result

    first_lines = decode(first_data)
    audit_lines = decode(audit_data)

    if len(audit_lines) > len(first_lines):
        lines = audit_lines
        chosen = "audit"
    else:
        lines = first_lines
        chosen = "first"

    raw = json.dumps(
        {
            "chosen": chosen,
            "first_count": len(first_lines),
            "audit_count": len(audit_lines),
            "first_raw": first_raw,
            "audit_raw": audit_raw,
        },
        ensure_ascii=False,
    )

    return (
        lines,
        raw,
    )


def partition_line_boxes(lines, object_height):

    if not lines:
        return []

    ordered = sorted(
        lines,
        key=lambda box: (
            (box[1] + box[3]) / 2.0,
            (box[0] + box[2]) / 2.0,
        ),
    )

    centers = [
        (box[1] + box[3]) / 2.0
        for box in ordered
    ]

    result = []

    for index, box in enumerate(ordered):

        x1, y1, x2, y2 = box

        if index > 0:
            boundary = int(
                round(
                    (
                        centers[index - 1]
                        + centers[index]
                    )
                    / 2.0
                )
            )

            if y1 < boundary < y2:
                y1 = boundary

        if index + 1 < len(ordered):
            boundary = int(
                round(
                    (
                        centers[index]
                        + centers[index + 1]
                    )
                    / 2.0
                )
            )

            if y1 < boundary < y2:
                y2 = boundary

        y1 = max(0, min(object_height - 1, y1))
        y2 = max(y1 + 1, min(object_height, y2))

        result.append(
            [x1, y1, x2, y2]
        )

    return result


def pad_line_box(
    box,
    width,
    height,
):

    x1, y1, x2, y2 = box

    line_height = max(
        1,
        y2 - y1,
    )

    pad_x = max(
        2,
        int(round(line_height * 0.12)),
    )

    # Minimal vertical padding is deliberate.
    # The smallest exact-line crops won our OCR tests.
    pad_y = 1

    return [
        max(0, x1 - pad_x),
        max(0, y1 - pad_y),
        min(width, x2 + pad_x),
        min(height, y2 + pad_y),
    ]


def tesseract_reads(
    image,
    base_path,
):

    gray = ImageOps.autocontrast(
        ImageOps.grayscale(
            image
        )
    )

    if gray.height < 60:

        scale = min(
            4,
            max(
                2,
                int(
                    math.ceil(
                        72
                        / max(
                            1,
                            gray.height,
                        )
                    )
                ),
            ),
        )

        gray = gray.resize(
            (
                gray.width
                * scale,

                gray.height
                * scale,
            ),
            Image.Resampling.LANCZOS,
        )

    ocr_path = (
        base_path.with_name(
            base_path.stem
            + "-ocr.png"
        )
    )

    gray.save(
        ocr_path
    )

    results = {}

    for psm in (
        6,
        7,
        8,
        13,
    ):

        process = subprocess.run(
            [
                "tesseract",
                str(
                    ocr_path
                ),
                "stdout",
                "-l",
                "eng",
                "--psm",
                str(psm),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )

        results[
            str(psm)
        ] = (
            " ".join(
                process.stdout.split()
            ).strip()
        )

    return (
        results,
        str(
            ocr_path
        ),
    )


def normalize_text(text):

    return re.sub(
        r"\s+",
        " ",
        str(
            text
            or ""
        ),
    ).strip().casefold()


def tess_consensus(reads):

    values = [
        value
        for value
        in reads.values()

        if normalize_text(
            value
        )
    ]

    if not values:
        return "", 0

    counts = Counter(
        normalize_text(
            value
        )
        for value
        in values
    )

    key, count = (
        counts.most_common(
            1
        )[0]
    )

    for value in values:

        if (
            normalize_text(
                value
            )
            == key
        ):
            return (
                value,
                count,
            )

    return "", 0


def qwen_read_line(
    image,
):

    prompt = """
This image contains exactly ONE physical line of comic lettering.

Read ONLY the visible lettering in this crop.

Rules:
- Do not infer missing words from context.
- Do not rewrite it into more natural English.
- Preserve punctuation when visible.
- Preserve unusual spelling, capitalization, repeated letters,
  and stylized wording.
- Ignore border fragments or artwork at the edges.
- The answer must represent only this one visible physical line.
- Never repeat a word or phrase unless it is visibly repeated.
- If the lettering cannot be read reliably, return an empty text
  string with LOW confidence instead of guessing or repeating.

Return ONLY JSON:

{"text":"exact visible text","confidence":"HIGH|MEDIUM|LOW"}
"""

    data, raw = qwen(
        image,
        prompt,
        120,
    )

    text = (
        str(
            data.get(
                "text",
                "",
            )
        ).strip()

        if isinstance(
            data,
            dict,
        )

        else ""
    )

    confidence = (
        str(
            data.get(
                "confidence",
                "",
            )
        ).upper()

        if isinstance(
            data,
            dict,
        )

        else ""
    )

    return (
        text,
        confidence,
        raw,
    )


def qwen_reconcile_object(
    image,
    role,
    line_records,
    assembled_text,
):

    evidence = []

    for line in line_records:

        evidence.append(
            {
                "line_id":
                    line.get(
                        "line_id",
                        "",
                    ),

                "tesseract_consensus":
                    line.get(
                        "tesseract_consensus",
                        "",
                    ),

                "tesseract_votes":
                    line.get(
                        "tesseract_votes",
                        0,
                    ),

                "qwen_line_read":
                    line.get(
                        "qwen_text",
                        "",
                    ),

                "line_candidate":
                    line.get(
                        "final_text",
                        "",
                    ),
            }
        )

    prompt = f"""
You are performing the FINAL transcription reconciliation for ONE
comic text object.

Object role:
{role}

You can see the COMPLETE original text object in the image.

Earlier narrow line crops produced this evidence:

{json.dumps(evidence, ensure_ascii=False, indent=2)}

Their mechanically assembled candidate was:

{assembled_text!r}

Your task is NOT to rewrite or improve the dialogue.

Instead, use the COMPLETE visible object as the authority and correct
only transcription errors caused by OCR, tight crops, overlapping
line crops, duplicated fragments, or missing edge characters.

Rules:

- Return exactly what is visibly written.
- Preserve unusual spelling.
- Preserve slang.
- Preserve names.
- Preserve repeated letters such as "Yessss".
- Preserve meaningful punctuation.
- Preserve sound effects.
- Do not paraphrase.
- Do not modernize grammar.
- Do not invent words merely because they would make better English.
- Remove duplicated fragments when the image shows them only once.
- Restore missing characters or words only when they are visibly
  supported by the image.
- Read the entire object from beginning to end.

Return ONLY JSON:

{{
  "text":"final exact visible transcription",
  "confidence":"HIGH|MEDIUM|LOW"
}}
"""

    data, raw = qwen(
        image,
        prompt,
        500,
    )

    if isinstance(
        data,
        dict,
    ):

        reconciled = str(
            data.get(
                "text",
                "",
            )
        ).strip()

        confidence = str(
            data.get(
                "confidence",
                "",
            )
        ).upper()

    else:

        reconciled = ""
        confidence = ""

    return (
        reconciled,
        confidence,
        raw,
    )


def process_page(
    source,
    page_number,
    total,
    *,
    force=False,
    pages_out=None,
):

    pages_root = (
        pages_out
        if pages_out is not None
        else PAGES_OUT
    )

    if pages_root is None:
        raise RuntimeError(
            "PAGES_OUT is not configured"
        )

    page_id = (
        f"{page_number:04d}"
    )

    page_dir = (
        pages_root
        / page_id
    )

    crops_dir = (
        page_dir
        / "crops"
    )

    page_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    crops_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    reader_path = (
        page_dir
        / "reader.json"
    )

    transcript_path = (
        page_dir
        / "transcript.txt"
    )

    digest = page_hash(
        source
    )

    if reader_path.is_file() and not force:

        try:

            old = json.loads(
                reader_path.read_text()
            )

            if (
                old.get(
                    "reader_engine"
                )
                == ENGINE

                and

                old.get(
                    "source_sha256"
                )
                == digest
            ):

                print(
                    f"PAGE {page_number}/{total} REUSE",
                    flush=True,
                )

                return old

        except Exception:
            pass

    print(
        f"PAGE {page_number}/{total}",
        flush=True,
    )

    with Image.open(
        source
    ) as loaded:

        page = (
            ImageOps.exif_transpose(
                loaded
            ).convert(
                "RGB"
            )
        )

    (
        page_memory,
        panel_specs,
        page_raw,
    ) = page_plan(
        page
    )

    result = {
        "reader_engine":
            ENGINE,

        "source_sha256":
            digest,

        "page_number":
            page_number,

        "filename":
            source.name,

        "page_memory":
            page_memory,

        "page_model_raw":
            page_raw,

        "panels":
            [],

        "dialogue":
            [],
    }

    reader_order = 0

    for panel_number, spec in enumerate(
        panel_specs,
        1,
    ):

        try:

            panel_box = to_px(
                spec.get(
                    "bbox_1000"
                ),
                page.width,
                page.height,
            )

        except Exception:
            continue

        panel_id = (
            f"P{panel_number:02d}"
        )

        panel = page.crop(
            tuple(
                panel_box
            )
        )

        (
            panel_memory,
            objects,
        ) = collect_objects(
            panel,
            page_memory,
        )

        panel_record = {
            "panel_id":
                panel_id,

            "bbox":
                panel_box,

            "memory":
                panel_memory,

            "objects":
                [],
        }

        for object_number, obj in enumerate(
            objects,
            1,
        ):

            object_id = (
                f"O{object_number:02d}"
            )

            object_box = (
                obj["box"]
            )

            object_crop = (
                panel.crop(
                    tuple(
                        object_box
                    )
                )
            )

            (
                lines,
                line_raw,
            ) = line_boxes(
                object_crop,
                page_memory,
                panel_memory,
                obj["role"],
            )

            object_record = {
                "object_id":
                    object_id,

                "role":
                    obj["role"],

                "bbox_in_panel":
                    object_box,

                "view":
                    obj["view"],

                "line_model_raw":
                    line_raw,

                "lines":
                    [],
            }

            final_lines = []

            lines = partition_line_boxes(
                lines,
                object_crop.height,
            )

            for line_number, line_box in enumerate(
                lines,
                1,
            ):

                line_id = (
                    f"L{line_number:02d}"
                )

                padded = pad_line_box(
                    line_box,
                    object_crop.width,
                    object_crop.height,
                )

                line_crop = (
                    object_crop.crop(
                        tuple(
                            padded
                        )
                    )
                )

                crop_path = (
                    crops_dir
                    / (
                        f"{panel_id}-"
                        f"{object_id}-"
                        f"{line_id}.png"
                    )
                )

                line_crop.save(
                    crop_path
                )

                (
                    tess_reads,
                    ocr_crop,
                ) = tesseract_reads(
                    line_crop,
                    crop_path,
                )

                (
                    consensus,
                    votes,
                ) = tess_consensus(
                    tess_reads
                )

                (
                    qwen_text,
                    qwen_confidence,
                    qwen_raw,
                ) = qwen_read_line(
                    line_crop
                )

                if (
                    qwen_text
                    and consensus
                    and
                    normalize_text(
                        qwen_text
                    )
                    ==
                    normalize_text(
                        consensus
                    )
                ):

                    final_text = (
                        consensus
                    )

                    final_source = (
                        "qwen+tesseract-agree"
                    )

                elif qwen_text:

                    final_text = (
                        qwen_text
                    )

                    final_source = (
                        "qwen-exact-line"
                    )

                else:

                    final_text = (
                        consensus
                    )

                    final_source = (
                        "tesseract-consensus"
                    )

                page_line_box = [
                    panel_box[0]
                    + object_box[0]
                    + padded[0],

                    panel_box[1]
                    + object_box[1]
                    + padded[1],

                    panel_box[0]
                    + object_box[0]
                    + padded[2],

                    panel_box[1]
                    + object_box[1]
                    + padded[3],
                ]

                object_record[
                    "lines"
                ].append(
                    {
                        "line_id":
                            line_id,

                        "bbox_in_object":
                            padded,

                        "bbox_on_page":
                            page_line_box,

                        "crop":
                            str(
                                crop_path
                            ),

                        "ocr_crop":
                            ocr_crop,

                        "tesseract":
                            tess_reads,

                        "tesseract_consensus":
                            consensus,

                        "tesseract_votes":
                            votes,

                        "qwen_text":
                            qwen_text,

                        "qwen_confidence_claim":
                            qwen_confidence,

                        "qwen_raw":
                            qwen_raw,

                        "final_text":
                            final_text,

                        "final_source":
                            final_source,
                    }
                )

                if final_text.strip():

                    final_lines.append(
                        final_text.strip()
                    )

            assembled_text = (
                " ".join(
                    final_lines
                ).strip()
            )

            (
                reconciled_text,
                reconcile_confidence,
                reconcile_raw,
            ) = qwen_reconcile_object(
                object_crop,
                obj["role"],
                object_record["lines"],
                assembled_text,
            )

            object_text = (
                reconciled_text
                or
                assembled_text
            )

            object_record[
                "assembled_text"
            ] = assembled_text

            object_record[
                "reconciled_text"
            ] = reconciled_text

            object_record[
                "reconcile_confidence_claim"
            ] = reconcile_confidence

            object_record[
                "reconcile_raw"
            ] = reconcile_raw

            object_record[
                "text_source"
            ] = (
                "qwen-object-reconciliation"
                if reconciled_text
                else
                "assembled-lines"
            )

            object_record[
                "text"
            ] = object_text

            panel_record[
                "objects"
            ].append(
                object_record
            )

            if object_text:

                reader_order += 1

                result[
                    "dialogue"
                ].append(
                    {
                        "reader_order":
                            reader_order,

                        "panel_id":
                            panel_id,

                        "role":
                            obj["role"],

                        "text":
                            object_text,
                    }
                )

        result[
            "panels"
        ].append(
            panel_record
        )

    reader_path.write_text(
        json.dumps(
            result,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    transcript = (
        "\n\n".join(
            item["text"]

            for item
            in result[
                "dialogue"
            ]
        )
    )

    transcript_path.write_text(
        (
            transcript + "\n"
            if transcript
            else ""
        ),
        encoding="utf-8",
    )

    return result



def page_dimensions(source):

    with Image.open(source) as loaded:

        page = ImageOps.exif_transpose(
            loaded
        )

        return page.size


def write_page_result(
    result,
    page_number,
    source,
    *,
    pages_out=None,
):

    pages_root = (
        pages_out
        if pages_out is not None
        else PAGES_OUT
    )

    page_id = f"{page_number:04d}"
    page_dir = pages_root / page_id
    page_dir.mkdir(parents=True, exist_ok=True)

    reader_path = page_dir / "reader.json"
    transcript_path = page_dir / "transcript.txt"
    error_path = page_dir / "error.json"

    result = dict(result)
    result["page_number"] = page_number
    result["filename"] = source.name
    result["source_sha256"] = page_hash(source)
    result["reader_engine"] = result.get(
        "reader_engine",
        ENGINE,
    )

    reader_path.write_text(
        json.dumps(
            result,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    transcript = "\n\n".join(
        item["text"]
        for item in result.get("dialogue", [])
    )

    transcript_path.write_text(
        (transcript + "\n") if transcript else "",
        encoding="utf-8",
    )

    if error_path.is_file():
        error_path.unlink()

    return result


def process_spread_page(
    source,
    page_number,
    total,
    *,
    force=True,
):
    """Forced overlapping left/right crops through process_page."""

    from spread_respider import (
        merge_spread_results,
        offset_page_geometry,
        spread_crop_rects,
    )

    print(
        f"PAGE {page_number}/{total} SPREAD",
        flush=True,
    )

    with Image.open(source) as loaded:

        page = (
            ImageOps.exif_transpose(
                loaded
            ).convert(
                "RGB"
            )
        )

    width, height = page.size

    left_box, right_box, geo = spread_crop_rects(
        width,
        height,
    )

    page_dir = PAGES_OUT / f"{page_number:04d}"
    work_dir = page_dir / "spread_work"

    if work_dir.exists():
        shutil.rmtree(work_dir)

    work_dir.mkdir(parents=True, exist_ok=True)

    halves_out = work_dir / "halves_out"
    halves_out.mkdir(parents=True, exist_ok=True)

    left_path = work_dir / "left.jpg"
    right_path = work_dir / "right.jpg"

    page.crop(left_box).save(
        left_path,
        quality=95,
    )

    page.crop(right_box).save(
        right_path,
        quality=95,
    )

    print(
        "SPREAD crops: "
        f"left={list(left_box)} "
        f"right={list(right_box)}",
        flush=True,
    )

    # Each half uses the exact existing process_page path.
    # Zero detections on a half is a successful result.
    left_result = process_page(
        left_path,
        1,
        2,
        force=True,
        pages_out=halves_out,
    )

    right_result = process_page(
        right_path,
        2,
        2,
        force=True,
        pages_out=halves_out,
    )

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

    merged = write_page_result(
        merged,
        page_number,
        source,
    )

    spread_meta = merged.get("spread", {})

    print(
        "SPREAD done: "
        f"left_count={spread_meta.get('left_count')} "
        f"right_count={spread_meta.get('right_count')} "
        f"merged_count={spread_meta.get('merged_count')} "
        f"deduplicated_count="
        f"{spread_meta.get('deduplicated_count')}",
        flush=True,
    )

    # Keep provenance log beside the page result.
    (
        page_dir
        / "spread.json"
    ).write_text(
        json.dumps(
            spread_meta,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    return merged


def process_page_with_mode(
    source,
    page_number,
    total,
    *,
    mode="auto",
    force=False,
):
    """Dispatch normal / forced-spread / auto-fallback processing."""

    from spread_respider import is_plausible_spread

    mode = (mode or "auto").lower()

    if mode == "spread":
        return process_spread_page(
            source,
            page_number,
            total,
            force=True,
        )

    if mode == "normal":
        return process_page(
            source,
            page_number,
            total,
            force=force,
        )

    # auto: normal first; only after genuine failure, try spread
    # when dimensions look like a double-page spread.
    try:
        return process_page(
            source,
            page_number,
            total,
            force=force,
        )

    except Exception as normal_exc:

        try:
            width, height = page_dimensions(
                source
            )
        except Exception:
            raise normal_exc

        if not is_plausible_spread(width, height):
            raise normal_exc

        print(
            f"PAGE {page_number}/{total} normal "
            f"failed ({normal_exc}); "
            "attempting spread fallback",
            flush=True,
        )

        try:
            return process_spread_page(
                source,
                page_number,
                total,
                force=True,
            )

        except Exception as spread_exc:

            raise RuntimeError(
                "Normal and spread processing failed: "
                f"normal={normal_exc}; "
                f"spread={spread_exc}"
            ) from spread_exc


def list_source_pages():

    if SOURCE is None or not SOURCE.is_dir():
        raise RuntimeError(
            f"SOURCE is not configured: {SOURCE!r}"
        )

    sources = sorted(
        [
            path
            for path in SOURCE.iterdir()
            if (
                path.is_file()
                and path.suffix.lower() in IMAGE_EXTS
            )
        ],
        key=natural_key,
    )

    if not sources:
        raise RuntimeError(
            "No comic page images found in "
            f"{SOURCE}"
        )

    return sources


def build_book(page_results, sources):

    pages = []
    total_regions = 0

    for index, result in enumerate(page_results, 1):

        source = sources[index - 1]
        page_id = f"{index:04d}"
        page_dir = PAGES_OUT / page_id
        dialogue = result.get("dialogue", [])
        total_regions += len(dialogue)

        pages.append(
            {
                "page_number": index,
                "page_id": page_id,
                "filename": result.get(
                    "filename",
                    source.name,
                ),
                "source_image": str(source),
                "reader_json": str(
                    page_dir / "reader.json"
                ),
                "transcript": str(
                    page_dir / "transcript.txt"
                ),
                "lane": "QWEN_SPIDER",
                "panel_count": len(
                    result.get("panels", [])
                ),
                "text_count": len(dialogue),
                "dialogue": dialogue,
                "processing_mode": (
                    (result.get("spread") or {}).get(
                        "processing_mode",
                        "normal",
                    )
                ),
            }
        )

    book = {
        "format": "kayock-comic-reader-book",
        "version": "spider-1",
        "source_folder": str(SOURCE),
        "page_count": len(pages),
        "total_text_regions": total_regions,
        "pages": pages,
        "reading_policy": (
            "Qwen page->panel->text-object->"
            "physical-line hierarchy; Tesseract "
            "evidence; blind Qwen exact-line "
            "resolution."
        ),
        "reader_engine": ENGINE,
    }

    book_path = OUT / "book.json"

    book_path.write_text(
        json.dumps(
            book,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    print(f"BOOK: {book_path}", flush=True)

    return book


def load_existing_page_result(page_number):

    reader_path = (
        PAGES_OUT
        / f"{page_number:04d}"
        / "reader.json"
    )

    if not reader_path.is_file():
        return None

    try:
        return json.loads(
            reader_path.read_text(
                encoding="utf-8"
            )
        )
    except Exception:
        return None



def page_needs_vl_work(source, page_number, *, force=False):
    """True when this page will call Qwen VL (not a digest reuse hit)."""

    if force:
        return True

    if PAGES_OUT is None:
        return True

    reader_path = (
        PAGES_OUT
        / f"{page_number:04d}"
        / "reader.json"
    )

    if not reader_path.is_file():
        return True

    try:
        old = json.loads(
            reader_path.read_text(encoding="utf-8")
        )
        if (
            old.get("reader_engine") == ENGINE
            and old.get("source_sha256") == page_hash(source)
        ):
            return False
    except Exception:
        return True

    return True


def _run_page_with_traffic_light(
    source,
    index,
    total,
    *,
    mode="auto",
    force=False,
    page_scope=None,
    traffic_light_smoke=False,
):
    """One page-level acquire → process (or smoke) → release."""

    from gpu_traffic_light_bridge import (
        TrafficLightDenied,
        TrafficLightTimeout,
        TrafficLightUnavailable,
        acquire_gpu_slot,
        priority_for_spider_run,
    )

    priority, operation = priority_for_spider_run(
        page=page_scope,
        mode=mode,
    )

    print(
        f"[traffic-light] page={index}/{total} "
        f"priority={priority} operation={operation}",
        flush=True,
    )

    with acquire_gpu_slot(
        priority=priority,
        operation=operation,
    ) as lease:
        print(
            f"[spider] processing page {index} "
            f"(traffic-light request {lease.request_id})",
            flush=True,
        )

        if traffic_light_smoke:
            print(
                f"[spider] traffic-light smoke only for page {index}",
                flush=True,
            )
            return {
                "reader_engine": ENGINE,
                "page_number": index,
                "traffic_light_smoke": True,
                "traffic_light": lease.to_dict(),
            }

        try:
            result = process_page_with_mode(
                source,
                index,
                total,
                mode=mode,
                force=force,
            )
        except (
            TrafficLightUnavailable,
            TrafficLightTimeout,
            TrafficLightDenied,
        ):
            raise
        except Exception:
            # Ensure caller still sees the original processing error;
            # acquire_gpu_slot releases in finally regardless.
            raise

        if isinstance(result, dict):
            result = dict(result)
            result["traffic_light"] = lease.to_dict()

        return result


def main(
    page=None,
    mode="auto",
    force=False,
    traffic_light_smoke=False,
):

    if not traffic_light_smoke:
        ensure_qwen()

    sources = list_source_pages()
    total = len(sources)
    failures = []
    page_results = [None] * total

    if page is not None:
        if page < 1 or page > total:
            raise RuntimeError(
                f"Page {page} out of range 1..{total}"
            )
        targets = [page]
        # Manual page actions force reprocessing.
        force = True
    else:
        targets = list(range(1, total + 1))

    for index in targets:

        source = sources[index - 1]

        try:
            if (
                not traffic_light_smoke
                and not page_needs_vl_work(
                    source,
                    index,
                    force=force,
                )
            ):
                # Reuse path: no Qwen VL, so do not occupy Traffic Light.
                result = process_page_with_mode(
                    source,
                    index,
                    total,
                    mode=mode,
                    force=force,
                )
            else:
                # Page-level ownership: one request covers normal +
                # in-page spread fallback (no second acquire).
                result = _run_page_with_traffic_light(
                    source,
                    index,
                    total,
                    mode=mode,
                    force=force,
                    page_scope=page,
                    traffic_light_smoke=traffic_light_smoke,
                )

            page_results[index - 1] = result

        except Exception as exc:

            failure = {
                "page": index,
                "source": str(source),
                "error": str(exc),
            }

            failures.append(failure)

            error_path = (
                PAGES_OUT
                / f"{index:04d}"
                / "error.json"
            )

            error_path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            error_path.write_text(
                json.dumps(
                    failure,
                    indent=2,
                ),
                encoding="utf-8",
            )

            print(
                f"PAGE {index}/{total} ERROR: {exc}",
                flush=True,
            )

    if traffic_light_smoke:
        print(
            "[spider] traffic-light smoke complete "
            f"(pages={targets})",
            flush=True,
        )
        return

    # For single-page runs, preserve sibling page results when present.
    if page is not None:
        for index in range(1, total + 1):
            if page_results[index - 1] is not None:
                continue
            existing = load_existing_page_result(index)
            if existing is not None:
                page_results[index - 1] = existing

    # Merge prior failures outside the targeted page set.
    prior_failures_path = OUT / "failed-pages.json"
    prior_failures = []

    if prior_failures_path.is_file():
        try:
            prior_failures = json.loads(
                prior_failures_path.read_text(
                    encoding="utf-8"
                )
            )
        except Exception:
            prior_failures = []

    targeted = set(targets)
    retained = [
        item
        for item in prior_failures
        if int(item.get("page", -1)) not in targeted
    ]

    # Drop retained failures that now have usable reader.json.
    retained = [
        item
        for item in retained
        if load_existing_page_result(
            int(item.get("page", -1))
        ) is None
    ]

    all_failures = retained + failures

    prior_failures_path.write_text(
        json.dumps(
            all_failures,
            indent=2,
        ),
        encoding="utf-8",
    )

    missing = [
        index
        for index, result in enumerate(page_results, 1)
        if result is None
    ]

    if missing or all_failures:
        # Still write a partial book when possible so single-page
        # recovery can progress the comic.
        present = [
            (index, result)
            for index, result in enumerate(page_results, 1)
            if result is not None
        ]

        if present and page is not None and not failures:
            # Single-page success with some siblings present:
            # build book only if every page is available.
            if not missing:
                build_book(page_results, sources)
            print(
                "Single-page respider complete for "
                f"page {page}.",
                flush=True,
            )
            return

        raise RuntimeError(
            "Spider failed on pages: "
            + ", ".join(
                str(item["page"])
                for item in all_failures
            )
            if all_failures
            else "Spider missing pages: "
            + ", ".join(str(i) for i in missing)
        )

    build_book(page_results, sources)


def _refuse_audition(output_dir):
    """Never let a respider overwrite a Vision Spider V2 audition package."""

    state = Path(output_dir).resolve().parent / "state.json"

    if not state.is_file():
        return

    try:
        data = json.loads(state.read_text(encoding="utf-8"))
    except Exception:
        return

    if data.get("audition"):
        print(
            "Refusing to respider an audition book; "
            "remove the audition state to replace it deliberately.",
            flush=True,
        )
        raise SystemExit(3)


if __name__ == "__main__":
    args = parse_args()
    _refuse_audition(args.output_dir)
    configure(args.source_dir, args.output_dir)
    main(
        page=args.page,
        mode=args.mode,
        traffic_light_smoke=bool(
            getattr(args, "traffic_light_smoke", False)
        ),
    )
