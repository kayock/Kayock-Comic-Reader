#!/usr/bin/env python3

from pathlib import Path
from datetime import datetime
from io import BytesIO

import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import urllib.request
import urllib.error
import zipfile
import wave

from PIL import Image, ImageOps


ROOT = Path(os.environ.get("KAYOCK_READER_ROOT", Path(__file__).resolve().parent))

COMICS = ROOT / "comics"
PREPARED = ROOT / "prepared"
PAGES = ROOT / "pages"
CACHE = ROOT / "cache"

VOICE_CONFIG = Path(
    os.environ.get("KAYOCK_VOICE_CONFIG", str(ROOT / "voice-config.json"))
)

VOICE_URL = os.environ.get("KAYOCK_VOICE_URL", "https://127.0.0.1:8766/speak")

SPIDER_WORKER = Path(__file__).resolve().with_name("spider_book.py")

SPIDER_ENGINE = "qwen3-vl-8b-hierarchical-spider-v1"

IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
}


if len(sys.argv) != 3:
    raise SystemExit(
        "Usage: prepare_comic.py COMIC_FILE VOICE_PROFILE"
    )


comic_name = sys.argv[1]
voice_profile = sys.argv[2]


if (
    not comic_name
    or Path(comic_name).name != comic_name
    or "\\" in comic_name
):
    raise SystemExit("Invalid comic filename")


COMIC = COMICS / comic_name

if not COMIC.is_file():
    raise SystemExit(
        f"Comic does not exist: {comic_name}"
    )


comic_id = COMIC.stem

if comic_id in {"", ".", ".."}:
    raise SystemExit("Invalid comic identifier")


WORK = PREPARED / comic_id
SOURCE = WORK / "source-pages"
V21_OUT = WORK / "v21"
STATE = WORK / "state.json"

PAGE_DIR = PAGES / comic_id
CACHE_DIR = CACHE / comic_id

WORK.mkdir(parents=True, exist_ok=True)
PAGE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def now():
    return datetime.now().isoformat(
        timespec="seconds"
    )


def load_json(path, default):
    try:
        return json.loads(
            path.read_text(
                encoding="utf-8"
            )
        )
    except Exception:
        return default


profiles = load_json(
    VOICE_CONFIG,
    {},
)

if voice_profile not in profiles:
    raise SystemExit(
        f"Unknown narration voice: {voice_profile}"
    )


VOICE_LABELS = {
    "father_fox": "Adam (Father Fox)",
    "eve": "Eve",
    "fenrir": "Fenrir",
    "onyx": "Onyx",
    "fable": "Fable",
    "daniel": "Daniel",
    "george": "George",
    "batman": "Batman",
    "optimus_prime": "Optimus Prime",
    "darth_vader": "Darth Vader",
}


def voice_label():
    profile = profiles.get(
        voice_profile,
        {},
    )

    return (
        profile.get("display_name")
        or profile.get("name")
        or VOICE_LABELS.get(
            voice_profile,
            voice_profile,
        )
    )


def source_signature():
    stat = COMIC.stat()

    return (
        f"{stat.st_size}:"
        f"{stat.st_mtime_ns}"
    )


SIGNATURE = source_signature()
STARTED = now()


def write_state(
    status,
    stage,
    current=0,
    total=0,
    error=None,
    **extra,
):
    data = {
        "comic":
            comic_name,

        "comic_id":
            comic_id,

        "status":
            status,

        "stage":
            stage,

        "current":
            int(current or 0),

        "total":
            int(total or 0),

        "voice":
            voice_profile,

        "voice_label":
            voice_label(),

        "pid":
            os.getpid(),

        "source_signature":
            SIGNATURE,

        "started_at":
            STARTED,

        "updated_at":
            now(),
    }

    if error:
        data["error"] = str(error)

    data.update(extra)

    temp = STATE.with_suffix(
        ".json.tmp"
    )

    temp.write_text(
        json.dumps(
            data,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    os.replace(
        temp,
        STATE,
    )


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


def image_to_jpeg(
    source,
    destination,
):
    with Image.open(source) as image:
        image = ImageOps.exif_transpose(
            image
        )

        if image.mode != "RGB":
            image = image.convert("RGB")

        image.save(
            destination,
            "JPEG",
            quality=95,
        )


def bytes_to_jpeg(
    data,
    destination,
):
    with Image.open(
        BytesIO(data)
    ) as image:

        image = ImageOps.exif_transpose(
            image
        )

        if image.mode != "RGB":
            image = image.convert("RGB")

        image.save(
            destination,
            "JPEG",
            quality=95,
        )


def extract_cbz():
    with zipfile.ZipFile(COMIC) as archive:

        members = sorted(
            [
                name
                for name in archive.namelist()
                if (
                    not name.endswith("/")
                    and
                    Path(name).suffix.lower()
                    in IMAGE_EXTS
                )
            ],
            key=natural_key,
        )

        if not members:
            raise RuntimeError(
                "No comic pages found in CBZ."
            )

        total = len(members)

        for index, member in enumerate(
            members,
            1,
        ):
            write_state(
                "extracting",
                "Extracting pages",
                index,
                total,
            )

            data = archive.read(
                member
            )

            destination = (
                SOURCE
                / f"{index:05d}.jpg"
            )

            bytes_to_jpeg(
                data,
                destination,
            )


def extract_cbr():
    if not shutil.which("unrar"):
        raise RuntimeError(
            "unrar is not installed."
        )

    listing = subprocess.run(
        [
            "unrar",
            "lb",
            str(COMIC),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    members = sorted(
        [
            line.strip()
            for line in listing.stdout.splitlines()
            if (
                line.strip()
                and
                Path(line.strip()).suffix.lower()
                in IMAGE_EXTS
            )
        ],
        key=natural_key,
    )

    if not members:
        raise RuntimeError(
            "No comic pages found in CBR."
        )

    total = len(members)

    for index, member in enumerate(
        members,
        1,
    ):
        write_state(
            "extracting",
            "Extracting pages",
            index,
            total,
        )

        result = subprocess.run(
            [
                "unrar",
                "p",
                "-inul",
                str(COMIC),
                member,
            ],
            check=True,
            stdout=subprocess.PIPE,
        )

        destination = (
            SOURCE
            / f"{index:05d}.jpg"
        )

        bytes_to_jpeg(
            result.stdout,
            destination,
        )


def extract_pdf():
    if not shutil.which("pdftoppm"):
        raise RuntimeError(
            "pdftoppm is not installed; "
            "PDF comic preparation is unavailable."
        )

    render_dir = (
        WORK
        / "pdf-render"
    )

    if render_dir.exists():
        shutil.rmtree(
            render_dir
        )

    render_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    write_state(
        "extracting",
        "Rendering PDF pages",
        0,
        0,
    )

    subprocess.run(
        [
            "pdftoppm",
            "-jpeg",
            "-r",
            "180",
            str(COMIC),
            str(render_dir / "page"),
        ],
        check=True,
    )

    rendered = sorted(
        render_dir.glob(
            "page-*.jpg"
        ),
        key=natural_key,
    )

    if not rendered:
        raise RuntimeError(
            "No pages rendered from PDF."
        )

    total = len(rendered)

    for index, source in enumerate(
        rendered,
        1,
    ):
        write_state(
            "extracting",
            "Normalizing PDF pages",
            index,
            total,
        )

        image_to_jpeg(
            source,
            SOURCE
            / f"{index:05d}.jpg",
        )

    shutil.rmtree(
        render_dir,
        ignore_errors=True,
    )


def extract_pages():
    suffix = COMIC.suffix.lower()

    if SOURCE.exists():
        shutil.rmtree(
            SOURCE
        )

    SOURCE.mkdir(
        parents=True,
        exist_ok=True,
    )

    if suffix == ".cbz":
        extract_cbz()

    elif suffix == ".cbr":
        extract_cbr()

    elif suffix == ".pdf":
        extract_pdf()

    else:
        raise RuntimeError(
            f"Unsupported comic type: {suffix}"
        )


def install_reader_pages():
    source_pages = sorted(
        SOURCE.glob("*.jpg"),
        key=natural_key,
    )

    if not source_pages:
        raise RuntimeError(
            "No extracted reader pages exist."
        )

    PAGE_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    for old in PAGE_DIR.glob(
        "comic-*"
    ):
        if old.is_file():
            old.unlink()

    total = len(source_pages)

    for index, source in enumerate(
        source_pages,
        1,
    ):
        shutil.copy2(
            source,
            PAGE_DIR
            / f"comic-{index:05d}.jpg",
        )

    return total


def spider_book_is_current():

    book_file = V21_OUT / "book.json"

    if not book_file.is_file():
        return False

    book = load_json(
        book_file,
        {},
    )

    return (
        book.get("reader_engine")
        ==
        SPIDER_ENGINE
    )


def run_spider(total):

    if not SPIDER_WORKER.is_file():
        raise RuntimeError(
            f"Spider worker missing: {SPIDER_WORKER}"
        )

    # Deliberately DO NOT delete V21_OUT.
    # Spider validates each completed page by engine + source SHA,
    # so interrupted full-comic runs can resume instead of starting over.
    V21_OUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    write_state(
        "analyzing",
        "Qwen Spider analysis",
        0,
        total,
        reader_engine=SPIDER_ENGINE,
    )

    process = subprocess.Popen(
        [
            sys.executable,
            str(SPIDER_WORKER),
            str(SOURCE),
            str(V21_OUT),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    if process.stdout is None:
        raise RuntimeError(
            "Could not capture Spider output."
        )

    for line in process.stdout:

        print(
            line,
            end="",
            flush=True,
        )

        match = re.search(
            r"\bPAGE\s+(\d+)/(\d+)\b",
            line,
        )

        if match:

            current = int(
                match.group(1)
            )

            reported_total = int(
                match.group(2)
            )

            write_state(
                "analyzing",
                "Qwen Spider analysis",
                current,
                reported_total,
                reader_engine=SPIDER_ENGINE,
            )

    return_code = process.wait()

    if return_code != 0:
        raise RuntimeError(
            "Qwen Spider failed with exit code "
            f"{return_code}"
        )

    book_file = V21_OUT / "book.json"

    if not book_file.is_file():
        raise RuntimeError(
            "Qwen Spider finished without book.json."
        )

    book = load_json(
        book_file,
        {},
    )

    actual_engine = book.get(
        "reader_engine"
    )

    if actual_engine != SPIDER_ENGINE:
        raise RuntimeError(
            "Spider reader_engine mismatch: "
            f"{actual_engine!r}"
        )


# KAYOCK_REGION_NARRATION_V2

def fetch_voice_wav(text, label=""):
    payload = json.dumps(
        {
            "text": text,
            "profile": voice_profile,
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        VOICE_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
        },
        method="POST",
    )

    context = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(
            request,
            context=context,
            timeout=900,
        ) as response:
            audio = response.read()

    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode(
                "utf-8",
                errors="replace",
            )
        except Exception:
            body = ""

        raise RuntimeError(
            f"TTS failed {label}: "
            f"HTTP {exc.code}: {body[:500]}"
        ) from exc

    if not audio:
        raise RuntimeError(
            f"TTS returned no audio {label}"
        )

    return audio



# KAYOCK_RVC_SAFE_CHUNKING_V1

def split_tts_for_rvc(
    text,
    max_chars=120,
    max_words=16,
):
    """
    Split one OCR dialogue region into RVC-safe pieces.

    This changes TTS transport only.
    It does not alter OCR regions or comic reading order.
    """

    text = re.sub(
        r"\s+",
        " ",
        str(text or ""),
    ).strip()

    if not text:
        return []

    if (
        len(text) <= max_chars
        and len(text.split()) <= max_words
    ):
        return [text]

    # First respect strong natural punctuation when available.
    natural_parts = re.split(
        r"(?<=[.!?;:])\s+",
        text,
    )

    pieces = []
    current_words = []
    current_chars = 0

    def flush():
        nonlocal current_words
        nonlocal current_chars

        if current_words:
            pieces.append(
                " ".join(current_words)
            )

        current_words = []
        current_chars = 0

    for natural_part in natural_parts:

        words = natural_part.split()

        for word in words:

            added_chars = (
                len(word)
                + (
                    1
                    if current_words
                    else 0
                )
            )

            would_exceed_words = (
                len(current_words) + 1
                > max_words
            )

            would_exceed_chars = (
                current_chars + added_chars
                > max_chars
            )

            if (
                current_words
                and (
                    would_exceed_words
                    or would_exceed_chars
                )
            ):
                flush()

            current_words.append(
                word
            )

            current_chars += (
                len(word)
                + (
                    1
                    if len(current_words) > 1
                    else 0
                )
            )

        # Prefer ending a chunk at strong punctuation
        # when the accumulated piece is already substantial.
        if (
            current_words
            and natural_part
            and natural_part[-1:] in ".!?;:"
            and (
                current_chars >= 60
                or len(current_words) >= 8
            )
        ):
            flush()

    flush()

    return pieces


def write_region_narration(
    utterances,
    destination,
    page_number,
    pause_ms=450,
    internal_pause_ms=140,
):
    """
    Speak each OCR region independently.

    Large regions are subdivided only for TTS/RVC memory safety.
    """

    chunks = []
    separators = []

    expected = None
    params = None

    total_regions = len(
        utterances
    )

    for region_number, utterance in enumerate(
        utterances,
        1,
    ):

        parts = split_tts_for_rvc(
            utterance
        )

        total_parts = len(parts)

        for part_number, part in enumerate(
            parts,
            1,
        ):

            label = (
                f"page {page_number:05d} "
                f"region {region_number}/{total_regions} "
                f"part {part_number}/{total_parts}"
            )

            print(
                f"Narrating {label} "
                f"({len(part)} chars / "
                f"{len(part.split())} words)",
                flush=True,
            )

            audio = fetch_voice_wav(
                part,
                label,
            )

            with wave.open(
                BytesIO(audio),
                "rb",
            ) as source:

                current = {
                    "channels":
                        source.getnchannels(),

                    "sample_width":
                        source.getsampwidth(),

                    "rate":
                        source.getframerate(),

                    "compression":
                        source.getcomptype(),

                    "compression_name":
                        source.getcompname(),
                }

                signature = (
                    current["channels"],
                    current["sample_width"],
                    current["rate"],
                    current["compression"],
                )

                frames = source.readframes(
                    source.getnframes()
                )

            if expected is None:

                expected = signature
                params = current

            elif signature != expected:

                raise RuntimeError(
                    f"WAV format changed during "
                    f"{label}"
                )

            chunks.append(
                frames
            )

            # Silence following this generated chunk.
            if part_number < total_parts:
                separators.append(
                    internal_pause_ms
                )

            elif region_number < total_regions:
                separators.append(
                    pause_ms
                )

    if not chunks:
        raise RuntimeError(
            f"No narration generated for "
            f"page {page_number}"
        )

    def make_silence(milliseconds):

        frame_count = int(
            params["rate"]
            * milliseconds
            / 1000.0
        )

        if params["sample_width"] == 1:
            silent_sample = b"\x80"
        else:
            silent_sample = (
                b"\x00"
                * params["sample_width"]
            )

        silent_frame = (
            silent_sample
            * params["channels"]
        )

        return (
            silent_frame
            * frame_count
        )

    temporary = destination.with_name(
        destination.name + ".tmp"
    )

    with wave.open(
        str(temporary),
        "wb",
    ) as output:

        output.setnchannels(
            params["channels"]
        )

        output.setsampwidth(
            params["sample_width"]
        )

        output.setframerate(
            params["rate"]
        )

        output.setcomptype(
            params["compression"],
            params["compression_name"],
        )

        for index, frames in enumerate(
            chunks
        ):

            output.writeframes(
                frames
            )

            if index < len(separators):

                output.writeframes(
                    make_silence(
                        separators[index]
                    )
                )

    os.replace(
        temporary,
        destination,
    )


def sanitize_for_tts(text):
    """
    Clean OCR text ONLY for speech.

    Canonical V21 OCR/transcripts are never modified.
    """

    text = str(text or "")

    # Invisible / formatting junk.
    text = text.replace("\u00ad", "")

    # Slashes are commonly OCR debris in comic balloons.
    # Make them word boundaries instead of spoken punctuation.
    text = text.replace("\\", " ")
    text = text.replace("/", " ")

    # Comic/OCR formatting debris.
    text = re.sub(
        r"[*_`|~^]+",
        "",
        text,
    )

    # Repeated punctuation can make TTS behave strangely.
    text = re.sub(
        r"\.{4,}",
        "...",
        text,
    )

    text = re.sub(
        r"-{3,}",
        "--",
        text,
    )

    text = re.sub(
        r"!{3,}",
        "!!",
        text,
    )

    text = re.sub(
        r"\?{3,}",
        "??",
        text,
    )

    # Comic lettering is usually ALL CAPS.
    # Long uppercase words can make Kokoro over-enunciate them
    # or treat parts as letter-like material.
    #
    # Preserve short things such as AI, DC, FBI, etc.
    def normalize_caps(match):
        return match.group(0).lower()

    text = re.sub(
        r"\b[A-Z][A-Z'-]{3,}\b",
        normalize_caps,
        text,
    )

    # A couple of harmless OCR/TTS-only corrections.
    # These do NOT alter the canonical OCR transcript.
    text = re.sub(
        r"\bgoernments\b",
        "governments",
        text,
        flags=re.IGNORECASE,
    )

    text = re.sub(
        r"\bgoverments\b",
        "governments",
        text,
        flags=re.IGNORECASE,
    )

    # Remove spaces before normal punctuation.
    text = re.sub(
        r"\s+([,.;:!?])",
        r"\1",
        text,
    )

    # Collapse leftover whitespace.
    text = re.sub(
        r"\s+",
        " ",
        text,
    ).strip()

    return text

def generate_narration():
    book_file = (
        V21_OUT
        / "book.json"
    )

    book = load_json(
        book_file,
        {},
    )

    pages = book.get(
        "pages",
        [],
    )

    if not pages:
        raise RuntimeError(
            "book.json contains no pages."
        )

    total = len(pages)

    narration_text_dir = (
        WORK
        / "narration-text"
    )

    narration_text_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    CACHE_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    # Remove the old narration/silent state.
    # The existing player still expects the historical
    # "-onyx.wav" filename, so that becomes our generic
    # narration compatibility filename regardless of
    # the selected single narrator.
    for old in CACHE_DIR.glob(
        "comic-*-onyx.wav"
    ):
        old.unlink()

    for old in CACHE_DIR.glob(
        "comic-*-silent.flag"
    ):
        old.unlink()

    for index, page in enumerate(
        pages,
        1,
    ):
        write_state(
            "narrating",
            "Generating narration",
            index,
            total,
            page_count=total,
        )

        dialogue = page.get(
            "dialogue",
            [],
        )

        utterances = []

        for item in dialogue:

            raw_text = str(
                item.get(
                    "text",
                    "",
                )
            ).strip()

            if not raw_text:
                continue

            clean_text = sanitize_for_tts(
                raw_text
            )

            if clean_text:
                utterances.append(
                    clean_text
                )

        (
            narration_text_dir
            / f"page-{index:05d}.txt"
        ).write_text(
            (
                "\n\n".join(
                    utterances
                )
                + (
                    "\n"
                    if utterances
                    else ""
                )
            ),
            encoding="utf-8",
        )

        wav = (
            CACHE_DIR
            / (
                f"comic-"
                f"{index:05d}"
                f"-onyx.wav"
            )
        )

        silent = (
            CACHE_DIR
            / (
                f"comic-"
                f"{index:05d}"
                f"-silent.flag"
            )
        )

        if not utterances:

            wav.unlink(
                missing_ok=True
            )

            silent.write_text(
                "silent\n",
                encoding="utf-8",
            )

            continue

        silent.unlink(
            missing_ok=True
        )

        write_region_narration(
            utterances,
            wav,
            page_number=index,
            pause_ms=450,
        )

    return total


def main():
    previous = load_json(
        STATE,
        {},
    )

    # KAYOCK_AUDITION_GUARD_V1
    # A Vision Spider V2 audition book owns a non-QWEN v21 package. Running the
    # normal preparation path would overwrite it, so refuse before the first
    # state write. The live books have no "audition" key and are unaffected.
    if previous.get("audition"):
        print(
            "Refusing to re-prepare an audition book; "
            "remove the audition state to replace it deliberately.",
            flush=True,
        )
        return

    write_state(
        "starting",
        "Starting preparation",
    )

    reusable = (
        previous.get(
            "source_signature"
        )
        ==
        SIGNATURE

        and
        spider_book_is_current()

        and
        SOURCE.is_dir()

        and
        any(
            SOURCE.glob(
                "*.jpg"
            )
        )
    )

    if reusable:
        print(
            "Source unchanged — reusing "
            "existing V21 OCR/order analysis.",
            flush=True,
        )

        source_total = len(
            list(
                SOURCE.glob(
                    "*.jpg"
                )
            )
        )

        write_state(
            "analyzing",
            "Reusing Qwen Spider analysis",
            source_total,
            source_total,
        )

        total = install_reader_pages()

    else:
        print(
            "Extracting comic pages...",
            flush=True,
        )

        extract_pages()

        total = install_reader_pages()

        print(
            "Running Qwen Spider pipeline...",
            flush=True,
        )

        run_spider(
            total
        )

    print(
        f"Generating narration with "
        f"{voice_label()}...",
        flush=True,
    )

    total = generate_narration()

    write_state(
        "ready",
        "Ready",
        total,
        total,
        page_count=total,
        prepared_at=now(),
        reader_engine=SPIDER_ENGINE,
    )

    print(
        "Preparation complete.",
        flush=True,
    )


try:
    main()

except Exception as exc:
    write_state(
        "error",
        "Preparation failed",
        error=str(exc),
    )

    print(
        f"PREPARATION FAILED: {exc}",
        file=sys.stderr,
        flush=True,
    )

    raise
