# Local setup and video export

- Linux and Python 3.10+.
- **Prepared books:** Python's standard library serves the reader. Install FFmpeg with the `libx264` and AAC encoders to export video. FFprobe is used by the export test.
- **Preparing books from scratch:** Install `requirements.txt` in a virtual environment. The upstream preparation workflow also expects Tesseract for OCR, Poppler (`pdftoppm`) for PDFs, and UnRAR for CBR files. Configure a compatible local vision service; see the `COMIC_VL_*` variables in `comic_vl_config.py`. Configure a compatible local text-to-speech `/speak` service via `KAYOCK_VOICE_URL`, and optionally point `KAYOCK_VOICE_CONFIG` to a voice profiles JSON. Legacy single-page detection also needs the compatible detector model at `models/detector-v4-s_int8.onnx`. Third-party model weights, services, source books, and voice files are not included.

To serve an existing prepared library:

```sh
export KAYOCK_READER_ROOT="/path/to/your/library"
mkdir -p "$KAYOCK_READER_ROOT"/{comics,pages,cache,prepared}
python3 viewer.py
```

Open <http://127.0.0.1:8781>. This is a local reader, not an authenticated public server. Keep the default localhost binding unless you understand the risks of exposing it to other devices. The reader can use an alternate port via `KAYOCK_READER_PORT`.

Open a ready book and click **Export MP4**, then **Download MP4**. The renderer preserves full pages at 1920×1080, uses the book's saved audio at its original rate, and holds intentionally silent art pages for ten seconds. It does not call TTS or an online API. Only one export runs at a time. Download before restarting the reader; it only keeps a few recent exports and does not change the source media.

CLI equivalent:

```sh
python3 video_export.py --root "$KAYOCK_READER_ROOT" --comic "My Comic.cbz" --output "My Comic.mp4"
python3 -m unittest -v test_video_export
```

The exporter uses a valid ready-state file in `prepared/<comic stem>/state.json` for page count and source validation. Each page must already have `pages/<comic stem>/comic-00001.png` (or JPG) and either `cache/<comic stem>/comic-00001-onyx.wav` or `cache/<comic stem>/comic-00001-silent.flag`, using five-digit 1-based page numbering.
