import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
import zlib

from video_export import prepared_pages, render


def image(path, width, height, color):
    def chunk(name, data):
        return (struct.pack(">I", len(data)) + name + data
                + struct.pack(">I", zlib.crc32(name + data)))
    raw = (b"\0" + bytes(color) * width) * height
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(
        b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def fixture(root):
    comic = "Fixture — café.cbz"
    name = Path(comic).stem
    for dir in ("comics", "pages", "cache", "prepared"):
        (root / dir / name).mkdir(parents=True)
    source = root / "comics" / comic
    source.write_bytes(b"test archive placeholder")
    stat = source.stat()
    (root / "prepared" / name / "state.json").write_text(json.dumps({
        "status": "ready", "source_signature": f"{stat.st_size}:{stat.st_mtime_ns}", "page_count": 2
    }))
    image(root / "pages" / name / "comic-00001.png", 100, 140, (235, 0, 0))
    image(root / "pages" / name / "comic-00002.png", 160, 90, (0, 235, 0))
    with wave.open(str(root / "cache" / name / "comic-00001-onyx.wav"), "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        w.writeframes(struct.pack("<hhhh", -12000, 0, 12000, 0) * 6000)
    (root / "cache" / name / "comic-00002-silent.flag").touch()
    return comic


class VideoExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.comic = fixture(self.root)

    def test_reads_ordered_pages(self):
        pages = prepared_pages(self.root, self.comic)
        self.assertEqual([p.image.name for p in pages], ["comic-00001.png", "comic-00002.png"])
        self.assertTrue(pages[0].audio)
        self.assertIsNone(pages[1].audio)

    def test_rejects_missing_audio_and_path_escape(self):
        marker = self.root / "cache" / Path(self.comic).stem / "comic-00002-silent.flag"
        marker.unlink()
        marker.symlink_to(self.root / "comics" / self.comic)
        with self.assertRaisesRegex(ValueError, "Page 2 has no narration"):
            prepared_pages(self.root, self.comic)
        for path in ("../../etc/passwd", "/etc/passwd.cbz", "evil\\book.cbz", ".secret.cbz"):
            with self.assertRaisesRegex(ValueError, "Invalid comic"):
                prepared_pages(self.root, path)

    def test_rejects_stale_preparation(self):
        (self.root / "comics" / self.comic).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Prepare the comic"):
            prepared_pages(self.root, self.comic)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_real_mp4_frame_geometry_audio_and_duration(self):
        output = self.root / "out.mp4"
        items = []
        pages = prepared_pages(self.root, self.comic)
        render(pages, output, lambda n, total: items.append((n, total)), silent_seconds=0.5)
        self.assertEqual(items, [(1, 2), (2, 2)])
        result = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)
        ]))
        video, audio = result["streams"]
        self.assertEqual((video["codec_name"], video["width"], video["height"]),
                         ("h264", 1920, 1080))
        self.assertEqual((audio["codec_name"], audio["sample_rate"]), ("aac", "48000"))
        self.assertAlmostEqual(float(video["duration"]), 1.5, delta=0.042)
        self.assertAlmostEqual(float(audio["duration"]), 1.5, delta=0.042)
        rgb = subprocess.check_output(["ffmpeg", "-loglevel", "error", "-ss", "0.5", "-i",
                                       str(output), "-vf", "scale=12:12", "-frames:v", "1",
                                       "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        self.assertLess(max(rgb[:3]), 12)  # first page has black side margins
        self.assertGreater(rgb[(6*12+6)*3], 180)
        rgb = subprocess.check_output(["ffmpeg", "-loglevel", "error", "-ss", "1.25", "-i",
                                       str(output), "-vf", "scale=12:12", "-frames:v", "1",
                                       "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        self.assertGreater(rgb[(6*12+6)*3+1], 180)
        with self.assertRaises(FileExistsError):
            render(pages, output)


if __name__ == "__main__":
    unittest.main()
