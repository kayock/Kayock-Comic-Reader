#!/usr/bin/env python3

import json
import os
import re
import ssl
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps


ROOT = Path(os.environ.get("KAYOCK_READER_ROOT", Path(__file__).resolve().parents[1]))

DEFAULT_CBZ = "example.cbz"
MODEL = ROOT / "models/detector-v4-s_int8.onnx"

VOICE_URL = os.environ.get("KAYOCK_VOICE_URL", "https://127.0.0.1:8766/speak")
VOICE = "onyx"

THRESHOLD = 0.50
TEXT_LABELS = {1, 2}  # speech text + free text/captions


if len(sys.argv) not in (2, 3):
    print(f"Usage: {sys.argv[0]} PAGE_NUMBER [COMIC_FILE]")
    raise SystemExit(2)

page_num = int(sys.argv[1])
comic_name = sys.argv[2] if len(sys.argv) == 3 else DEFAULT_CBZ

# Only allow a comic basename from our comics directory.
if Path(comic_name).name != comic_name:
    raise SystemExit("Invalid comic filename")

COMIC = ROOT / "comics" / comic_name

if not COMIC.is_file():
    raise SystemExit(f"Comic not found: {comic_name}")

comic_type = COMIC.suffix.lower()

if comic_type not in {".cbz", ".cbr"}:
    raise SystemExit("This reader path currently supports CBZ and CBR")

comic_id = COMIC.stem

PAGE_DIR = ROOT / "pages" / comic_id
CACHE_DIR = ROOT / "cache" / comic_id

PAGE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)

image_path = PAGE_DIR / f"comic-{page_num:05d}.jpg"
wav_path = CACHE_DIR / f"comic-{page_num:05d}-{VOICE}.wav"


# ---------------------------------------------------------
# Extract requested page from CBZ / CBR
# ---------------------------------------------------------

def natural_key(name):
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", name)
    ]


if comic_type == ".cbz":
    with zipfile.ZipFile(COMIC) as z:
        members = sorted(
            [
                name for name in z.namelist()
                if name.lower().endswith((".jpg", ".jpeg", ".png"))
            ],
            key=natural_key,
        )

        if page_num < 1 or page_num > len(members):
            raise SystemExit(
                f"Page {page_num} not found; comic has {len(members)} pages"
            )

        member = members[page_num - 1]
        image_bytes = z.read(member)

else:
    listing = subprocess.run(
        ["unrar", "lb", str(COMIC)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    members = sorted(
        [
            name.strip()
            for name in listing.stdout.splitlines()
            if name.lower().endswith((".jpg", ".jpeg", ".png"))
        ],
        key=natural_key,
    )

    if page_num < 1 or page_num > len(members):
        raise SystemExit(
            f"Page {page_num} not found; comic has {len(members)} pages"
        )

    member = members[page_num - 1]

    extracted = subprocess.run(
        ["unrar", "p", "-inul", str(COMIC), member],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    image_bytes = extracted.stdout


if member.lower().endswith(".png"):
    image_path = image_path.with_suffix(".png")

image_path.write_bytes(image_bytes)


print(f"=== PAGE {page_num} ===")
print("Source:", member)


# ---------------------------------------------------------
# Comic text detection
# ---------------------------------------------------------

img = Image.open(image_path).convert("RGB")
w, h = img.size

resized = img.resize(
    (640, 640),
    Image.Resampling.BILINEAR,
)

arr = np.asarray(resized, dtype=np.float32) / 255.0
arr = np.transpose(arr, (2, 0, 1))[None, ...]

orig_sizes = np.array(
    [[w, h]],
    dtype=np.int64,
)

session = ort.InferenceSession(
    str(MODEL),
    providers=["CPUExecutionProvider"],
)

labels, boxes, scores = session.run(
    None,
    {
        "images": arr,
        "orig_target_sizes": orig_sizes,
    },
)


# ---------------------------------------------------------
# Keep text regions
# ---------------------------------------------------------

items = []

for label, box, score in zip(
    labels[0],
    boxes[0],
    scores[0],
):
    if int(label) not in TEXT_LABELS:
        continue

    if float(score) < THRESHOLD:
        continue

    x1, y1, x2, y2 = map(int, box)

    items.append({
        "box": (x1, y1, x2, y2),
        "cx": (x1 + x2) / 2,
        "cy": (y1 + y2) / 2,
    })


# ---------------------------------------------------------
# Approximate comic reading order
# ---------------------------------------------------------

items.sort(key=lambda d: d["cy"])

rows = []
row_tolerance = h * 0.08

for item in items:
    for row in rows:
        avg_y = sum(x["cy"] for x in row) / len(row)

        if abs(item["cy"] - avg_y) < row_tolerance:
            row.append(item)
            break
    else:
        rows.append([item])

ordered = []

for row in rows:
    row.sort(key=lambda d: d["cx"])
    ordered.extend(row)


# ---------------------------------------------------------
# OCR each detected region
# ---------------------------------------------------------

lines = []

for n, item in enumerate(ordered, 1):
    x1, y1, x2, y2 = item["box"]

    pad = 12

    x1 = max(0, x1 - pad)
    y1 = max(0, y1 - pad)
    x2 = min(w, x2 + pad)
    y2 = min(h, y2 + pad)

    crop = img.crop((x1, y1, x2, y2))

    gray = ImageOps.grayscale(crop)
    gray = ImageOps.autocontrast(gray)

    crop_path = CACHE_DIR / f"page-{page_num:05d}-region-{n:02d}.png"
    gray.save(crop_path)

    proc = subprocess.run(
        [
            "tesseract",
            str(crop_path),
            "stdout",
            "-l", "eng",
            "--psm", "6",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )

    text = " ".join(proc.stdout.split())

    # Mild removal of obvious balloon-edge garbage.
    text = re.sub(r'^[^A-Za-z0-9"\']+', "", text)
    text = re.sub(r'[^A-Za-z0-9.!?,;:\'"-]+$', "", text)

    if text:
        lines.append(text)
        print(f"{len(lines):02d}. {text}")


if not lines:
    print("No readable comic text found — marked as silent page")
    raise SystemExit(0)


# ---------------------------------------------------------
# Send whole ordered page to Onyx
# ---------------------------------------------------------

spoken = " ".join(lines)

# Final TTS sanitation gate.
# Comic OCR can mistake balloon borders/artwork for reverse-solidus
# characters. None of these should ever reach the speech engine.
spoken = re.sub(r"[\\\uFF3C\uFE68\u29F5]", " ", spoken)

# Defensive fallback: if OCR ever emits the literal word instead
# of the symbol, do not let the narrator announce it.
spoken = re.sub(r"\bback\s*slash\b", " ", spoken, flags=re.IGNORECASE)

# Kokoro tends to pronounce standalone comic-book "IT" as I-T.
spoken = re.sub(r"(?<![A-Za-z'])IT(?![A-Za-z'])", "it", spoken)

# Clean whitespace left by removed OCR junk.
spoken = re.sub(r"\s+", " ", spoken).strip()

payload = json.dumps({
    "text": spoken,
    "profile": VOICE,
    "speed": 1.0,
}, ensure_ascii=False).encode("utf-8")

print("=== EXACT JSON PAYLOAD ===")
print(payload.decode("utf-8"))

request = urllib.request.Request(
    VOICE_URL,
    data=payload,
    headers={"Content-Type": "application/json"},
)

ctx = ssl._create_unverified_context()

print()
print("=== ONYX ===")

with urllib.request.urlopen(
    request,
    context=ctx,
    timeout=120,
) as response:
    wav_path.write_bytes(response.read())

print("Audio:", wav_path)


# ---------------------------------------------------------
# Playback
# ---------------------------------------------------------

if os.environ.get("KAYOCK_PREPARE_ONLY") == "1":
    print("Prepared page without playback")
else:
    subprocess.run(
        ["aplay", str(wav_path)],
        check=True,
    )
