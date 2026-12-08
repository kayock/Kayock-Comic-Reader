"""Render the Comic Reader's prepared images and narration to a local MP4."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

WIDTH, HEIGHT, FPS = 1920, 1080, 24
RATE = 48000
SILENT_SECONDS = 10
FORMATS = {".cbz", ".cbr", ".pdf"}
ROOT = Path(os.environ.get("KAYOCK_READER_ROOT", Path(__file__).resolve().parent))


@dataclass(frozen=True)
class Page:
    image: Path
    audio: Path | None


def scoped_file(path: Path, root: Path) -> Path | None:
    """Media must resolve inside its corresponding library directory."""
    if path.is_file() and path.resolve().is_relative_to(root.resolve()):
        return path.resolve()
    return None


def prepared_pages(root: Path, comic: str) -> list[Page]:
    if (not comic or Path(comic).name != comic or "\\" in comic or "\x00" in comic
            or comic.startswith(".") or Path(comic).suffix.lower() not in FORMATS):
        raise ValueError("Invalid comic filename.")
    source = scoped_file(root / "comics" / comic, root / "comics")
    if source is None:
        raise ValueError("Comic not found.")
    stem = Path(comic).stem
    prepared = root / "prepared"
    state_path = scoped_file(prepared / stem / "state.json", prepared)
    if state_path is None:
        raise ValueError("Prepare the comic and its narration first.")
    stat = source.stat()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    count = state.get("page_count", state.get("total"))
    if (state.get("status") != "ready"
            or state.get("source_signature") != f"{stat.st_size}:{stat.st_mtime_ns}"
            or type(count) is not int or not 0 < count <= 10000):
        raise ValueError("Prepare the comic and its narration first.")
    pages, cache = root / "pages", root / "cache"
    result = []
    for number in range(1, count + 1):
        item = f"comic-{number:05d}"
        image = next((path for ext in ("jpg", "png")
                      if (path := scoped_file(pages / stem / f"{item}.{ext}", pages))), None)
        audio = scoped_file(cache / stem / f"{item}-onyx.wav", cache)
        if image is None:
            raise ValueError(f"Page {number} image is missing.")
        if audio is None and scoped_file(cache / stem / f"{item}-silent.flag", cache) is None:
            raise ValueError(f"Page {number} has no narration or silent-page marker.")
        result.append(Page(image, audio))
    return result


def _ffmpeg(*args, **kwargs):
    try:
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *map(str, args)],
            check=True, stderr=subprocess.PIPE, **kwargs)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("FFmpeg failed: " + exc.stderr.decode(errors="replace").strip()) from exc


def render(pages: list[Page], output: Path, progress=None, *, silent_seconds=SILENT_SECONDS):
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not installed.")
    if not pages or not math.isfinite(silent_seconds) or silent_seconds <= 0:
        raise ValueError("At least one page and a positive silent-page dwell are required.")
    output = output.absolute()
    if output.suffix.lower() != ".mp4":
        raise ValueError("The output filename must end in .mp4.")
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    samples_per_frame = RATE // FPS
    # Assemble a continuous PCM audio track, aligning page boundaries to video
    # frames. Encode AAC only once to avoid adding encoder padding at every turn.
    with tempfile.TemporaryDirectory(prefix=".comic-export-", dir=output.parent) as directory:
        work = Path(directory)
        track = work / "narration.pcm"
        concat = work / "video.txt"
        entries = []
        with track.open("wb") as narration:
            for number, page in enumerate(pages, 1):
                if page.audio:
                    pcm = _ffmpeg("-i", page.audio, "-map", "0:a:0", "-vn", "-ac", "1",
                                  "-ar", RATE, "-f", "s16le", "pipe:1",
                                  stdout=subprocess.PIPE).stdout
                    if not pcm or len(pcm) % 2:
                        raise ValueError(f"Page {number} narration is empty or invalid.")
                else:
                    pcm = b"\x00" * (2 * round(silent_seconds * RATE))
                frames = math.ceil(len(pcm) / (2 * samples_per_frame))
                narration.write(pcm)
                narration.write(b"\x00" * (frames * samples_per_frame * 2 - len(pcm)))
                name = f"page-{number:05d}.mp4"
                _ffmpeg("-loop", "1", "-framerate", FPS, "-i", page.image, "-an",
                        "-vf", f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:"
                               f"force_divisible_by=2,setsar=1,"
                               f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,format=yuv420p",
                        "-filter_threads", "1", "-frames:v", frames, "-c:v", "libx264",
                        "-threads", "2", "-preset", "ultrafast", "-crf", "20",
                        "-tune", "stillimage", "-g", "240", work / name)
                entries.append(f"file '{name}'\n")
                if progress:
                    progress(number, len(pages))
        concat.write_text("".join(entries), encoding="ascii")
        result = work / "output.mp4"
        _ffmpeg("-f", "concat", "-safe", "1", "-i", concat,
                "-f", "s16le", "-ar", RATE, "-ac", "1", "-i", track,
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
                "-b:a", "128k", "-movflags", "+faststart", result)
        # Hard link in the same filesystem so another concurrent render cannot
        # overwrite a previously completed output.
        output.hardlink_to(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--comic", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        render(prepared_pages(args.root, args.comic), args.output,
               lambda number, total: print(f"Rendered page {number}/{total}", flush=True))
    except (ValueError, RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
