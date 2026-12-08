#!/usr/bin/env python3

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote
import json
import html
import os
import subprocess
import sys
import shutil

from video_jobs import VideoJobs

VIDEO_JOBS = VideoJobs()


ROOT = Path(os.environ.get("KAYOCK_READER_ROOT", Path(__file__).resolve().parent))
HOST = os.environ.get("KAYOCK_READER_HOST", "127.0.0.1")
PORT = int(os.environ.get("KAYOCK_READER_PORT", "8781"))

# KAYOCK_PREP_CONSTANTS_V1
PREPARED_ROOT = ROOT / "prepared"
CODE_ROOT = Path(__file__).resolve().parent
PREPARE_WORKER = CODE_ROOT / "prepare_comic.py"
VOICE_CONFIG = Path(
    os.environ.get("KAYOCK_VOICE_CONFIG", str(ROOT / "voice-config.json"))
)


HTML = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kayock Comic Reader</title>

<style>
html, body {
    margin: 0;
    width: 100%;
    height: 100%;
    background: #000;
    overflow: hidden;
    font-family: system-ui, sans-serif;
}

#page {
    width: 100vw;
    height: 100vh;
    object-fit: contain;
    display: block;
    background: #000;
}

#controls {
    position: fixed;
    left: 50%;
    bottom: 18px;
    transform: translateX(-50%);
    display: flex;
    gap: 10px;
    align-items: center;
    padding: 10px 14px;
    border-radius: 12px;
    background: rgba(0,0,0,.78);
    color: white;
    z-index: 10;
}

button {
    font-size: 1rem;
    padding: 9px 14px;
    cursor: pointer;
}

#status {
    min-width: 170px;
    text-align: center;
}

/* Ghost controls */
#controls {
    transition: opacity .35s ease;
}

#controls.ghost {
    opacity: 0;
    pointer-events: none;
}


#controls {
    box-sizing: border-box;
    width: max-content;
    max-width: calc(100vw - 20px);
    flex-wrap: wrap;
    justify-content: center;
}

#controls.ghost:has(:focus-visible) {
    opacity: 1;
    pointer-events: auto;
}

@media (max-width: 700px) {
    #controls { gap: 6px; padding: 8px; bottom: 10px; }
    #controls button { font-size: .9rem; min-height: 40px; padding: 5px 8px; }
    #status { min-width: 0; width: 100%; }
}

</style>
</head>

<body>

<img id="page" alt="Comic page">

<div id="controls">
    <button id="prev" aria-label="Previous page">◀</button>
    <button id="start">▶ Read</button>
    <button id="next" aria-label="Next page">▶</button>
    <button id="respiderPage">Respider Page</button>
    <button id="respiderSpread">Respider as Spread</button>
    <span id="visionStatus" title="Comic Reader vision backend">Vision: …</span>
    <button id="openComic">📂 Open Comic</button>
    <button id="exportMp4">Export MP4</button>
    <a id="videoDownload" hidden style="color:#9fe5ff">Download MP4</a>
    <span id="videoStatus" role="status"></span>
    <input
        id="comicFile"
        type="file"
        accept=".cbz,.cbr,.pdf"
        hidden
    >

    <label>
        Speed
        <input
            id="speed"
            type="range"
            min="0.55"
            max="1.25"
            step="0.05"
            value="0.75"
        >
        <span id="speedValue">0.75×</span>
    </label>

    <span id="status" role="status"></span>
</div>

<audio id="audio"></audio>

<script>
const params = new URLSearchParams(location.search);

let current = Number(params.get("page") || 1);
let running = false;

const img = document.getElementById("page");
const audio = document.getElementById("audio");
const status = document.getElementById("status");
const speed = document.getElementById("speed");
const speedValue = document.getElementById("speedValue");
const openComic = document.getElementById("openComic");
const comicFile = document.getElementById("comicFile");

async function uploadComic(file) {
    if (!file) return;

    const name = file.name.toLowerCase();

    if (
        !name.endsWith(".cbz") &&
        !name.endsWith(".cbr") &&
        !name.endsWith(".pdf")
    ) {
        status.textContent = "Unsupported comic type";
        return;
    }

    status.textContent = `Uploading ${file.name}...`;
    openComic.disabled = true;

    try {
        const response = await fetch(
            `/upload?name=${encodeURIComponent(file.name)}`,
            {
                method: "POST",
                body: file,
                headers: {
                    "Content-Type": "application/octet-stream"
                }
            }
        );

        const data = await response.json();

        if (!response.ok || !data.ok) {
            throw new Error(data.error || "Upload failed");
        }

        status.textContent = `Imported ${data.name}`;
    } catch (err) {
        console.error(err);
        status.textContent = `Upload failed: ${err.message}`;
    } finally {
        openComic.disabled = false;
        comicFile.value = "";
    }
}

openComic.addEventListener("click", () => comicFile.click());

comicFile.addEventListener("change", () => {
    uploadComic(comicFile.files[0]);
});

document.addEventListener("dragover", (event) => {
    event.preventDefault();
});

document.addEventListener("drop", (event) => {
    event.preventDefault();

    if (event.dataTransfer.files.length) {
        uploadComic(event.dataTransfer.files[0]);
    }
});

audio.preservesPitch = true;
audio.webkitPreservesPitch = true;

function applySpeed() {
    const value = Number(speed.value);
    audio.playbackRate = value;
    speedValue.textContent = `${value.toFixed(2)}×`;
}

speed.addEventListener("input", applySpeed);
applySpeed();

const DEFAULT_COMIC = "example.cbz";
const currentComic = params.get("comic") || DEFAULT_COMIC;
const readButton = document.getElementById("start");
const exportMp4 = document.getElementById("exportMp4");
const videoDownload = document.getElementById("videoDownload");
const videoStatus = document.getElementById("videoStatus");

async function exportRequest(path, options) {
    const response = await fetch(path, options);
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Video export unavailable.");
    return result;
}

exportMp4.onclick = async () => {
    exportMp4.disabled = true;
    videoDownload.hidden = true;
    videoStatus.textContent = "Starting video export…";
    try {
        const job = await exportRequest("/video-export", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({comic: currentComic})
        });
        const query = new URLSearchParams({id: job.id});
        for (;;) {
            const data = await exportRequest(`/video-export?${query}`, {cache: "no-store"});
            if (data.state === "error") throw new Error(data.error);
            if (data.state === "ready") {
                videoStatus.textContent = "Video ready";
                videoDownload.href = `/video-export/download?${query}`;
                videoDownload.hidden = false;
                break;
            }
            videoStatus.textContent = `Rendered ${data.current}/${data.total} pages…`;
            await new Promise(resolve => setTimeout(resolve, 1200));
        }
    } catch (error) {
        videoStatus.textContent = error.message || "Video export failed.";
    } finally {
        exportMp4.disabled = false;
    }
};
let generation = 0;
let dwellTimer = null;
let media = null;
let advancing = false;

function cancelPlayback() {
    generation++;
    running = false;
    advancing = false;
    clearTimeout(dwellTimer);
    audio.pause();
    readButton.textContent = "▶ Read";
}

async function getMedia(page) {
    const query = new URLSearchParams({comic: currentComic, page});
    const response = await fetch(`/page-media?${query}`, {cache: "no-store"});
    if (!response.ok) throw new Error("Page metadata unavailable");
    return response.json();
}

function showPage(page, nextMedia) {
    current = page;
    media = nextMedia;
    status.textContent = `Page ${page}`;
    img.src = media.image;
    if (media.audio) {
        audio.src = `${media.audio}?v=${Date.now()}`;
    } else {
        audio.removeAttribute("src");
    }
    audio.load();
    applySpeed();
}

async function navigate(page) {
    cancelPlayback();
    const token = generation;
    try {
        const nextMedia = await getMedia(page);
        if (token !== generation) return;
        if (nextMedia.image) showPage(page, nextMedia);
        else status.textContent = page === current
            ? `Page ${page} not prepared`
            : `Stopped at page ${current}`;
    } catch (_) {
        if (token === generation) status.textContent = `Could not load page ${page}`;
    }
}

function stopReading(message) {
    cancelPlayback();
    status.textContent = message;
}

async function advance(token) {
    if (!running || token !== generation || advancing) return;
    advancing = true;
    const nextPage = current + 1;
    try {
        const nextMedia = await getMedia(nextPage);
        if (token !== generation) return;
        if (!nextMedia.image) {
            stopReading(`Stopped at page ${current}`);
            return;
        }
        showPage(nextPage, nextMedia);
        advancing = false;
        readPage(token);
    } catch (_) {
        if (token === generation) stopReading(`Could not load page ${nextPage}`);
    }
}

async function readPage(token) {
    if (!running || token !== generation) return;
    if (media.silent && !media.audio) {
        status.textContent = `Art page ${current} · 10 seconds`;
        dwellTimer = setTimeout(() => advance(token), 10000);
        return;
    }
    if (!media.audio) {
        stopReading(`Stopped: no audio for page ${current}`);
        return;
    }
    if (audio.ended) audio.currentTime = 0;
    status.textContent = `Reading page ${current}`;
    try {
        await audio.play();
    } catch (_) {
        if (token === generation) stopReading(`Audio unavailable for page ${current}`);
    }
}

audio.addEventListener("ended", () => {
    if (audio.ended) advance(generation);
});

readButton.onclick = () => {
    if (running) {
        stopReading(`Paused on page ${current}`);
        return;
    }
    if (!media) return;
    running = true;
    readButton.textContent = "Ⅱ Pause";
    if (!document.fullscreenElement && document.documentElement.requestFullscreen) {
        document.documentElement.requestFullscreen().catch(() => {});
    }
    readPage(++generation);
};

document.getElementById("prev").onclick = () => navigate(Math.max(1, current - 1));
document.getElementById("next").onclick = () => navigate(current + 1);

async function respiderCurrent(mode) {
    cancelPlayback();
    const page = current;
    const token = generation;

    const label =
        mode === "spread"
            ? "Respider as Spread"
            : "Respider Page";

    status.textContent =
        `Waiting for GPU Traffic Light… (${label}, page ${page})`;

    try {
        const response = await fetch(
            "/respider-page",
            {
                method: "POST",
                headers: {
                    "Content-Type":
                        "application/json"
                },
                body: JSON.stringify({
                    comic: currentComic,
                    page,
                    mode: mode
                })
            }
        );

        const data = await response.json();

        if (!response.ok || !data.ok) {
            throw new Error(
                data.error
                || "Respider failed"
            );
        }

        const count =
            typeof data.text_count === "number"
                ? data.text_count
                : "?";

        if (token !== generation) return;
        const nextMedia = await getMedia(page);
        if (token !== generation) return;
        if (nextMedia.image) showPage(page, nextMedia);
        const requestId = data.traffic_light?.request_id;
        status.textContent = `Processed page ${page} · ${count} text region(s)`
            + (requestId ? ` · tl ${requestId} · Released` : "");
    } catch (error) {
        if (token === generation) status.textContent = `${label} failed: ${error.message}`;
    }
}

document.getElementById("respiderPage").onclick = () => {
    respiderCurrent("normal");
};

document.getElementById("respiderSpread").onclick = () => {
    respiderCurrent("spread");
};

async function refreshVisionStatus() {
    const el = document.getElementById("visionStatus");
    if (!el) return;

    try {
        const response = await fetch(
            "/vision-status",
            { cache: "no-store" }
        );
        const data = await response.json();
        if (!data.ok) {
            el.textContent = "Vision: Unavailable";
            return;
        }
        el.textContent = "Vision: " + (data.label || data.state || "?");
        el.title =
            "endpoint=" + (data.endpoint || "")
            + "\nexpected=" + (data.expected_model || "")
            + "\nactual=" + (data.actual_model || "")
            + "\n" + (data.detail || "");
    } catch (error) {
        el.textContent = "Vision: Unavailable";
    }
}

refreshVisionStatus();
setInterval(refreshVisionStatus, 15000);

navigate(current);

// Ghost controls
const controls = document.getElementById("controls");
let ghostTimer = null;

function showControls() {
    controls.classList.remove("ghost");

    clearTimeout(ghostTimer);
    ghostTimer = setTimeout(() => {
        controls.classList.add("ghost");
    }, 3000);
}

document.addEventListener("mousemove", showControls);
document.addEventListener("pointerdown", showControls);
document.addEventListener("touchstart", showControls, {passive: true});
document.addEventListener("keydown", showControls);

showControls();

</script>

</body>
</html>
"""


# KAYOCK_PREP_HELPERS_V1

ACTIVE_PREP_STATES = {
    "starting",
    "extracting",
    "analyzing",
    "narrating",
}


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


def process_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False

    if pid <= 0:
        return False

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def comic_source_signature(comic_name):
    comic = (
        ROOT
        / "comics"
        / comic_name
    )

    if not comic.is_file():
        return None

    stat = comic.stat()

    return (
        f"{stat.st_size}:"
        f"{stat.st_mtime_ns}"
    )


def comic_state_path(comic_name):
    comic_id = Path(
        comic_name
    ).stem

    return (
        PREPARED_ROOT
        / comic_id
        / "state.json"
    )


def read_comic_state(comic_name):
    path = comic_state_path(
        comic_name
    )

    if not path.is_file():
        return {
            "status":
                "not_prepared"
        }

    try:
        state = json.loads(
            path.read_text(
                encoding="utf-8"
            )
        )
    except Exception:
        return {
            "status":
                "not_prepared"
        }

    current_signature = (
        comic_source_signature(
            comic_name
        )
    )

    if (
        state.get("status")
        ==
        "ready"

        and
        state.get(
            "source_signature"
        )
        !=
        current_signature
    ):
        state = dict(
            state
        )

        state["status"] = (
            "not_prepared"
        )

        state["stage"] = (
            "Comic changed — prepare again"
        )

    if (
        state.get("status")
        in ACTIVE_PREP_STATES

        and
        state.get("pid")

        and
        not process_alive(
            state.get("pid")
        )
    ):
        state = dict(
            state
        )

        state["status"] = "error"
        state["stage"] = (
            "Preparation interrupted"
        )
        state["error"] = (
            "Preparation process is no longer running."
        )

    return state


def get_voice_profiles():
    try:
        data = json.loads(
            VOICE_CONFIG.read_text(
                encoding="utf-8"
            )
        )

        if isinstance(
            data,
            dict,
        ):
            return data

    except Exception:
        pass

    return {
        "father_fox": {
            "voice":
                "am_adam",

            "speed":
                0.92,
        }
    }


def voice_label(key, profile=None):
    profile = profile or {}

    return (
        profile.get(
            "display_name"
        )
        or
        profile.get(
            "name"
        )
        or
        VOICE_LABELS.get(
            key,
            key.replace(
                "_",
                " ",
            ).title(),
        )
    )


class Handler(SimpleHTTPRequestHandler):

    def send_head(self):
        # Only prepared images and cached narration are public static media.
        try:
            media = Path(self.translate_path(self.path)).resolve()
            relative = media.relative_to(ROOT.resolve())
        except (OSError, RuntimeError, ValueError):
            self.send_error(404)
            return None
        formats = {"pages": {".jpg", ".jpeg", ".png"}, "cache": {".wav", ".flag"}}
        if len(relative.parts) != 3 or media.suffix.lower() not in formats.get(relative.parts[0], set()):
            self.send_error(404)
            return None
        return super().send_head()

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()

        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        parsed = urlparse(self.path)

        if parsed.path == "/video-export":
            # A third-party site cannot send this JSON POST without CORS permission.
            if self.headers.get_content_type() != "application/json":
                self.send_json({"error": "Expected JSON."}, 415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                comic = payload["comic"]
                if not isinstance(comic, str):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                self.send_json({"error": "Invalid export request."}, 400)
                return
            try:
                job_id = VIDEO_JOBS.start(ROOT, comic)
            except (ValueError, OSError) as exc:
                self.send_json({"error": str(exc) if isinstance(exc, ValueError)
                                else "Unable to start video export."}, 400)
            else:
                self.send_json({"id": job_id}, 202)
            return

        # KAYOCK_PAGE_RESPIDER_V1
        if parsed.path == "/respider-page":

            try:
                length = int(
                    self.headers.get(
                        "Content-Length",
                        "0",
                    )
                )
            except ValueError:
                length = 0

            try:
                payload = json.loads(
                    self.rfile.read(
                        length
                    ).decode(
                        "utf-8"
                    )
                    if length
                    else "{}"
                )
            except Exception:
                self.send_json(
                    {
                        "ok": False,
                        "error": "Invalid JSON",
                    },
                    400,
                )
                return

            comic_name = str(
                payload.get(
                    "comic",
                    "",
                )
            )

            mode = str(
                payload.get(
                    "mode",
                    "normal",
                )
            ).lower()

            try:
                page_number = int(
                    payload.get(
                        "page",
                        0,
                    )
                )
            except Exception:
                page_number = 0

            if mode not in {"normal", "spread"}:
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "mode must be normal or spread",
                    },
                    400,
                )
                return

            if (
                not comic_name
                or Path(comic_name).name
                != comic_name
                or "\\" in comic_name
            ):
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Invalid comic filename",
                    },
                    400,
                )
                return

            if page_number < 1:
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Invalid page number",
                    },
                    400,
                )
                return

            comic_id = Path(comic_name).stem
            source_dir = (
                PREPARED_ROOT
                / comic_id
                / "source-pages"
            )
            output_dir = (
                PREPARED_ROOT
                / comic_id
                / "v21"
            )
            spider = CODE_ROOT / "spider_book.py"

            if not source_dir.is_dir():
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Prepared source-pages not found; "
                            "prepare the comic first",
                    },
                    404,
                )
                return

            if not spider.is_file():
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            f"Spider missing: {spider}",
                    },
                    500,
                )
                return

            output_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            log_file = (
                PREPARED_ROOT
                / comic_id
                / "respider.log"
            )

            try:
                with log_file.open("ab") as log:
                    log.write(
                        (
                            "\n--- respider page="
                            f"{page_number} "
                            f"mode={mode} ---\n"
                        ).encode()
                    )

                    process = subprocess.run(
                        [
                            sys.executable,
                            str(spider),
                            str(source_dir),
                            str(output_dir),
                            "--page",
                            str(page_number),
                            "--mode",
                            mode,
                        ],
                        cwd=str(ROOT),
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        text=False,
                    )

            except Exception as exc:
                self.send_json(
                    {
                        "ok": False,
                        "error": str(exc),
                    },
                    500,
                )
                return

            reader_path = (
                output_dir
                / "pages"
                / f"{page_number:04d}"
                / "reader.json"
            )

            if process.returncode != 0:
                error = (
                    f"Respider exited with code "
                    f"{process.returncode}"
                )

                error_path = (
                    output_dir
                    / "pages"
                    / f"{page_number:04d}"
                    / "error.json"
                )

                if error_path.is_file():
                    try:
                        err = json.loads(
                            error_path.read_text(
                                encoding="utf-8"
                            )
                        )
                        error = str(
                            err.get("error", error)
                        )
                    except Exception:
                        pass

                self.send_json(
                    {
                        "ok": False,
                        "error": error,
                        "log": str(log_file),
                        "traffic_light": parse_traffic_light_meta_from_log(log_file),
                    },
                    500,
                )
                return

            text_count = 0
            spread_meta = None

            if reader_path.is_file():
                try:
                    reader = json.loads(
                        reader_path.read_text(
                            encoding="utf-8"
                        )
                    )
                    text_count = len(
                        reader.get("dialogue", [])
                    )
                    spread_meta = reader.get("spread")
                except Exception:
                    pass

            self.send_json(
                {
                    "ok": True,
                    "comic": comic_name,
                    "page": page_number,
                    "mode": mode,
                    "text_count": text_count,
                    "spread": spread_meta,
                    "reader_json": str(reader_path),
                    "traffic_light": parse_traffic_light_meta_from_log(log_file),
                }
            )
            return

        # KAYOCK_PREP_POST_V1
        if parsed.path == "/prepare-book":

            try:
                length = int(
                    self.headers.get(
                        "Content-Length",
                        "0",
                    )
                )
            except ValueError:
                length = 0

            try:
                payload = json.loads(
                    self.rfile.read(
                        length
                    ).decode(
                        "utf-8"
                    )
                    if length
                    else "{}"
                )
            except Exception:
                self.send_json(
                    {
                        "ok": False,
                        "error": "Invalid JSON",
                    },
                    400,
                )
                return

            comic_name = str(
                payload.get(
                    "comic",
                    "",
                )
            )

            voice = str(
                payload.get(
                    "voice",
                    "father_fox",
                )
            )

            if (
                not comic_name
                or
                Path(comic_name).name
                !=
                comic_name
                or
                "\\"
                in
                comic_name
            ):
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Invalid comic filename",
                    },
                    400,
                )
                return

            comic_file = (
                ROOT
                / "comics"
                / comic_name
            )

            if (
                not comic_file.is_file()
                or
                comic_file.suffix.lower()
                not in {
                    ".cbz",
                    ".cbr",
                    ".pdf",
                }
            ):
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Comic not found",
                    },
                    404,
                )
                return

            profiles = (
                get_voice_profiles()
            )

            if voice not in profiles:
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Unknown narration voice",
                    },
                    400,
                )
                return

            current_state = (
                read_comic_state(
                    comic_name
                )
            )

            if (
                current_state.get(
                    "status"
                )
                in
                ACTIVE_PREP_STATES

                and
                process_alive(
                    current_state.get(
                        "pid"
                    )
                )
            ):
                self.send_json(
                    {
                        "ok": True,
                        "already_running":
                            True,
                        "state":
                            current_state,
                    }
                )
                return

            prep_dir = (
                PREPARED_ROOT
                / comic_file.stem
            )

            prep_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            log_file = (
                prep_dir
                / "prepare.log"
            )

            try:
                with log_file.open(
                    "ab"
                ) as log:

                    process = subprocess.Popen(
                        [
                            sys.executable,
                            str(
                                PREPARE_WORKER
                            ),
                            comic_name,
                            voice,
                        ],
                        cwd=str(ROOT),
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )

            except Exception as exc:
                self.send_json(
                    {
                        "ok": False,
                        "error": str(exc),
                    },
                    500,
                )
                return

            self.send_json(
                {
                    "ok": True,
                    "started": True,
                    "pid":
                        process.pid,
                    "comic":
                        comic_name,
                    "voice":
                        voice,
                    "voice_label":
                        voice_label(
                            voice,
                            profiles.get(
                                voice,
                                {},
                            ),
                        ),
                }
            )
            return

        if parsed.path != "/upload":
            self.send_json(
                {"ok": False, "error": "Not found"},
                404,
            )
            return

        args = parse_qs(parsed.query)
        name = args.get("name", [""])[0]

        if (
            not name
            or Path(name).name != name
            or "\\" in name
        ):
            self.send_json(
                {"ok": False, "error": "Invalid filename"},
                400,
            )
            return

        suffix = Path(name).suffix.lower()

        if suffix not in {".cbz", ".cbr", ".pdf"}:
            self.send_json(
                {"ok": False, "error": "Unsupported comic type"},
                400,
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0

        if length <= 0:
            self.send_json(
                {"ok": False, "error": "Empty upload"},
                400,
            )
            return

        comics_dir = ROOT / "comics"
        comics_dir.mkdir(parents=True, exist_ok=True)

        destination = comics_dir / name
        temporary = comics_dir / f".{name}.uploading"

        remaining = length

        try:
            with temporary.open("wb") as out:
                while remaining:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))

                    if not chunk:
                        raise IOError("Upload ended early")

                    out.write(chunk)
                    remaining -= len(chunk)

            os.replace(temporary, destination)

        except Exception as exc:
            temporary.unlink(missing_ok=True)

            self.send_json(
                {"ok": False, "error": str(exc)},
                500,
            )
            return

        self.send_json({
            "ok": True,
            "name": name,
            "bytes": length,
        })

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path in {"/video-export", "/video-export/download"}:
            job_id = parse_qs(parsed.query).get("id", [""])[0]
            if parsed.path == "/video-export":
                job = VIDEO_JOBS.status(job_id)
                if job is None:
                    self.send_json({"error": "Video job not found."}, 404)
                else:
                    self.send_json(job)
            else:
                download = VIDEO_JOBS.open_download(job_id)
                if download is None:
                    self.send_json({"error": "Video not ready or no longer available."}, 404)
                else:
                    stream, filename = download
                    with stream:
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp4")
                        self.send_header("Content-Disposition",
                                         "attachment; filename=Comic.mp4; filename*=UTF-8''"
                                         + quote(filename, safe=""))
                        self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        shutil.copyfileobj(stream, self.wfile)
            return

        if parsed.path == "/page-media":
            args = parse_qs(parsed.query)
            comic = args.get("comic", [""])[0]
            try:
                page = int(args.get("page", ["0"])[0])
            except ValueError:
                page = 0
            if not comic or Path(comic).name != comic or not (0 < page <= 100000):
                self.send_json({"error": "Invalid comic or page"}, 400)
                return

            comic_id = Path(comic).stem
            name = f"comic-{page:05d}"
            page_dir = ROOT / "pages" / comic_id
            cache_dir = ROOT / "cache" / comic_id
            image = next(
                (file.name for ext in ("jpg", "png")
                 if (file := page_dir / f"{name}.{ext}").is_file()), None
            )
            wav = f"{name}-onyx.wav"
            base = quote(comic_id, safe="")
            self.send_json({
                "image": f"/pages/{base}/{image}" if image else None,
                "audio": f"/cache/{base}/{wav}" if (cache_dir / wav).is_file() else None,
                "silent": (cache_dir / f"{name}-silent.flag").is_file(),
            })
            return

        # KAYOCK_PREP_STATUS_V1
        # KAYOCK_VISION_STATUS_V1
        if parsed.path == "/vision-status":
            try:
                from comic_vl_backend import probe_endpoint

                status = probe_endpoint()
                payload = status.as_dict()
                payload["ok"] = True
                self.send_json(payload)
            except Exception as exc:
                self.send_json(
                    {
                        "ok": False,
                        "state": "unavailable",
                        "label": "Unavailable",
                        "error": str(exc),
                    },
                    500,
                )
            return

        if parsed.path == "/prepare-status":

            args = parse_qs(
                parsed.query
            )

            comic_name = args.get(
                "comic",
                [""],
            )[0]

            if (
                not comic_name
                or
                Path(comic_name).name
                !=
                comic_name
            ):
                self.send_json(
                    {
                        "ok": False,
                        "error":
                            "Invalid comic filename",
                    },
                    400,
                )
                return

            state = (
                read_comic_state(
                    comic_name
                )
            )

            state["ok"] = True

            self.send_json(
                state
            )
            return

        if parsed.path == "/":
            root_args = parse_qs(parsed.query)

            if "comic" not in root_args:
                comics_dir = ROOT / "comics"
                comics_dir.mkdir(parents=True, exist_ok=True)

                comics = sorted(
                    f for f in comics_dir.iterdir()
                    if f.is_file()
                    and f.suffix.lower() in {".cbz", ".cbr", ".pdf"}
                    and not f.name.startswith(".")
                )

                # KAYOCK_PREP_CARDS_V1
                cards = []
                profiles = get_voice_profiles()

                for comic in comics:

                    title = html.escape(
                        comic.stem
                    )

                    comic_attr = html.escape(
                        comic.name,
                        quote=True,
                    )

                    href = (
                        "/?comic="
                        + quote(
                            comic.name,
                            safe="",
                        )
                        + "&page=1"
                    )

                    state = (
                        read_comic_state(
                            comic.name
                        )
                    )

                    prep_status = (
                        state.get(
                            "status",
                            "not_prepared",
                        )
                    )

                    selected_voice = (
                        state.get(
                            "voice",
                            "father_fox",
                        )
                    )

                    if (
                        selected_voice
                        not in
                        profiles
                    ):
                        selected_voice = (
                            "father_fox"
                        )

                    options = []

                    for key, profile in profiles.items():

                        selected = (
                            " selected"
                            if
                            key
                            ==
                            selected_voice
                            else
                            ""
                        )

                        label = html.escape(
                            voice_label(
                                key,
                                profile,
                            )
                        )

                        key_attr = html.escape(
                            key,
                            quote=True,
                        )

                        options.append(
                            (
                                f'<option '
                                f'value="{key_attr}"'
                                f'{selected}>'
                                f'{label}'
                                f'</option>'
                            )
                        )

                    voice_options = "".join(
                        options
                    )

                    if prep_status == "ready":

                        label = html.escape(
                            state.get(
                                "voice_label",
                                voice_label(
                                    selected_voice,
                                    profiles.get(
                                        selected_voice,
                                        {},
                                    ),
                                ),
                            )
                        )

                        status_text = (
                            f"● Ready · {label}"
                        )

                        status_class = "ready"
                        prepare_label = "Re-prepare"
                        disabled = ""

                        read_html = (
                            f'<a class="read-link" '
                            f'href="{href}">'
                            f'▶ Read'
                            f'</a>'
                        )

                    elif (
                        prep_status
                        in
                        ACTIVE_PREP_STATES
                    ):

                        stage = html.escape(
                            str(
                                state.get(
                                    "stage",
                                    "Preparing",
                                )
                            )
                        )

                        current = int(
                            state.get(
                                "current",
                                0,
                            )
                            or
                            0
                        )

                        total = int(
                            state.get(
                                "total",
                                0,
                            )
                            or
                            0
                        )

                        if total:
                            status_text = (
                                f"● {stage} · "
                                f"{current}/{total}"
                            )
                        else:
                            status_text = (
                                f"● {stage}"
                            )

                        status_class = (
                            "preparing"
                        )

                        prepare_label = (
                            "Preparing…"
                        )

                        disabled = (
                            " disabled"
                        )

                        read_html = (
                            '<span class="read-wait">'
                            'Preparing…'
                            '</span>'
                        )

                    elif prep_status == "error":

                        message = html.escape(
                            str(
                                state.get(
                                    "error",
                                    "Preparation failed",
                                )
                            )
                        )

                        status_text = (
                            f"● Error · {message}"
                        )

                        status_class = "error"
                        prepare_label = "Try again"
                        disabled = ""

                        read_html = (
                            '<span class="read-wait">'
                            'Not ready'
                            '</span>'
                        )

                    else:

                        status_text = (
                            "● Not prepared"
                        )

                        status_class = (
                            "not-prepared"
                        )

                        prepare_label = (
                            "Prepare"
                        )

                        disabled = ""

                        read_html = (
                            '<span class="read-wait">'
                            'Prepare to read'
                            '</span>'
                        )

                    select_disabled = (
                        " disabled"
                        if
                        prep_status
                        in
                        ACTIVE_PREP_STATES
                        else
                        ""
                    )

                    cards.append(f"""
<div
    class="comic"
    data-comic="{comic_attr}"
    data-state="{prep_status}"
>
    <div class="title">{title}</div>

    <div
        class="prep-status {status_class}"
        data-role="prep-status"
    >{status_text}</div>

    <div class="prepare-row">

        <select
            class="voice-select"
            aria-label="Narration voice"
            {select_disabled}
        >
            {voice_options}
        </select>

        <button
            class="prepare-btn"
            type="button"
            data-comic="{comic_attr}"
            {disabled}
        >{prepare_label}</button>

    </div>

    <div class="read-slot">
        {read_html}
    </div>
</div>
""")

                if not cards:
                    cards.append(
                        '<div class="empty">No comics found in the library.</div>'
                    )

                library_html = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kayock Comic Library</title>
<style>
* { box-sizing: border-box; }
body {
    margin: 0;
    background: #111;
    color: #eee;
    font-family: system-ui, sans-serif;
}
.wrap {
    max-width: 1000px;
    margin: auto;
    padding: 28px 20px 60px;
}
h1 {
    margin: 0 0 6px;
    font-size: 34px;
}
.sub {
    color: #aaa;
    margin-bottom: 28px;
}
.grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 16px;
}
.comic {
    display: block;
    padding: 22px;
    border: 1px solid #444;
    border-radius: 14px;
    background: #1b1b1b;
    color: white;
    text-decoration: none;
}
.comic:hover {
    background: #262626;
    border-color: #777;
}

.library-tools {
    display: flex;
    align-items: center;
    gap: 14px;
    margin: 0 0 24px 0;
    flex-wrap: wrap;
}

#libraryUpload {
    appearance: none;
    border: 1px solid #666;
    background: #222;
    color: #fff;
    padding: 11px 18px;
    border-radius: 9px;
    font-size: 16px;
    cursor: pointer;
}

#libraryUpload:hover {
    background: #333;
}

#libraryUpload:disabled {
    opacity: .55;
    cursor: wait;
}

#libraryStatus {
    color: #aaa;
    font-size: 14px;
}

.title {
    font-size: 21px;
    font-weight: 700;
    line-height: 1.25;
}
.open {
    margin-top: 14px;
    color: #bbb;
}
/* KAYOCK_PREP_CARD_CSS_V1 */

.prep-status {
    margin-top: 14px;
    min-height: 22px;
    font-size: 14px;
    line-height: 1.35;
}

.prep-status.ready {
    color: #9fe8a9;
}

.prep-status.preparing {
    color: #f2d17c;
}

.prep-status.error {
    color: #ff9d9d;
}

.prep-status.not-prepared {
    color: #999;
}

.prepare-row {
    display: flex;
    gap: 9px;
    margin-top: 14px;
    flex-wrap: wrap;
}

.voice-select,
.prepare-btn {
    border: 1px solid #555;
    background: #252525;
    color: #eee;
    border-radius: 8px;
    padding: 9px 10px;
    font-size: 14px;
}

.voice-select {
    flex: 1 1 160px;
    min-width: 0;
}

.prepare-btn {
    cursor: pointer;
    font-weight: 650;
}

.prepare-btn:hover:not(:disabled) {
    background: #353535;
}

.prepare-btn:disabled,
.voice-select:disabled {
    opacity: .55;
    cursor: wait;
}

.read-slot {
    margin-top: 15px;
}

.read-link {
    display: inline-block;
    color: white;
    text-decoration: none;
    font-weight: 700;
}

.read-link:hover {
    text-decoration: underline;
}

.read-wait {
    color: #777;
    font-size: 14px;
}

.empty {
    padding: 25px;
    color: #aaa;
}
</style>
</head>
<body>
<div class="wrap">
    <h1>Kayock Comic Library</h1>
    <div class="sub">Choose a comic to start reading.</div>

    <div class="library-tools">
        <button id="libraryUpload" type="button">
            Load Comics
        </button>

        <input
            id="libraryComicFile"
            type="file"
            accept=".cbz,.cbr,.pdf"
            hidden
        >

        <span id="libraryStatus"></span>
    </div>

    <div class="grid">
""" + "".join(cards) + """
    </div>
</div>

<script>
const libraryUpload =
    document.getElementById("libraryUpload");

const libraryComicFile =
    document.getElementById("libraryComicFile");

const libraryStatus =
    document.getElementById("libraryStatus");


libraryUpload.addEventListener(
    "click",
    () => libraryComicFile.click()
);


libraryComicFile.addEventListener(
    "change",
    async () => {

        const file =
            libraryComicFile.files[0];

        if (!file) {
            return;
        }

        const name =
            file.name.toLowerCase();

        if (
            !name.endsWith(".cbz")
            &&
            !name.endsWith(".cbr")
            &&
            !name.endsWith(".pdf")
        ) {
            libraryStatus.textContent =
                "Unsupported comic type.";

            libraryComicFile.value = "";

            return;
        }


        libraryUpload.disabled = true;

        libraryStatus.textContent =
            `Uploading ${file.name}...`;


        try {

            const response =
                await fetch(
                    `/upload?name=${encodeURIComponent(file.name)}`,
                    {
                        method: "POST",
                        body: file,
                        headers: {
                            "Content-Type":
                                "application/octet-stream"
                        }
                    }
                );


            const data =
                await response.json();


            if (
                !response.ok
                ||
                !data.ok
            ) {
                throw new Error(
                    data.error
                    ||
                    "Upload failed"
                );
            }


            libraryStatus.textContent =
                `Imported ${data.name}`;


            // The library page reads ROOT/comics dynamically,
            // so reloading immediately creates the new title card.
            window.location.href = "/";


        } catch (error) {

            console.error(error);

            libraryStatus.textContent =
                `Upload failed: ${error.message}`;

            libraryUpload.disabled = false;

            libraryComicFile.value = "";
        }
    }
);

// KAYOCK_PREP_LIBRARY_JS_V1

function prepStatusText(data) {

    if (data.status === "ready") {
        return `● Ready · ${
            data.voice_label || data.voice || "Narration"
        }`;
    }

    if (data.status === "error") {
        return `● Error · ${
            data.error || "Preparation failed"
        }`;
    }

    if (
        [
            "starting",
            "extracting",
            "analyzing",
            "narrating"
        ].includes(data.status)
    ) {
        const stage =
            data.stage || "Preparing";

        if (data.total) {
            return `● ${stage} · ${
                data.current || 0
            }/${data.total}`;
        }

        return `● ${stage}`;
    }

    return "● Not prepared";
}


async function refreshPreparationCard(card) {

    const comic =
        card.dataset.comic;

    try {

        const response =
            await fetch(
                `/prepare-status?comic=${
                    encodeURIComponent(comic)
                }`,
                {
                    cache: "no-store"
                }
            );

        const data =
            await response.json();

        if (!data.ok) {
            return;
        }

        const oldState =
            card.dataset.state || "";

        card.dataset.state =
            data.status || "not_prepared";

        const status =
            card.querySelector(
                '[data-role="prep-status"]'
            );

        const button =
            card.querySelector(
                ".prepare-btn"
            );

        const voice =
            card.querySelector(
                ".voice-select"
            );

        if (status) {
            status.textContent =
                prepStatusText(data);

            status.className =
                "prep-status";

            if (data.status === "ready") {
                status.classList.add(
                    "ready"
                );
            } else if (
                data.status === "error"
            ) {
                status.classList.add(
                    "error"
                );
            } else if (
                [
                    "starting",
                    "extracting",
                    "analyzing",
                    "narrating"
                ].includes(
                    data.status
                )
            ) {
                status.classList.add(
                    "preparing"
                );
            } else {
                status.classList.add(
                    "not-prepared"
                );
            }
        }

        const active =
            [
                "starting",
                "extracting",
                "analyzing",
                "narrating"
            ].includes(
                data.status
            );

        if (button) {
            button.disabled =
                active;

            if (active) {
                button.textContent =
                    "Preparing…";
            } else if (
                data.status === "error"
            ) {
                button.textContent =
                    "Try again";
            } else if (
                data.status === "ready"
            ) {
                button.textContent =
                    "Re-prepare";
            } else {
                button.textContent =
                    "Prepare";
            }
        }

        if (voice) {
            voice.disabled =
                active;
        }

        if (
            data.status === "ready"
            &&
            oldState !== "ready"
        ) {
            window.location.reload();
        }

    } catch (error) {
        console.error(
            "Preparation status error:",
            error
        );
    }
}


async function refreshPreparationCards() {

    const cards =
        document.querySelectorAll(
            ".comic[data-comic]"
        );

    for (const card of cards) {
        await refreshPreparationCard(
            card
        );
    }
}


document.querySelectorAll(
    ".prepare-btn"
).forEach(
    button => {

        button.addEventListener(
            "click",
            async event => {

                event.preventDefault();
                event.stopPropagation();

                const card =
                    button.closest(
                        ".comic"
                    );

                if (!card) return;

                const comic =
                    card.dataset.comic;

                const voice =
                    card.querySelector(
                        ".voice-select"
                    ).value;

                const status =
                    card.querySelector(
                        '[data-role="prep-status"]'
                    );

                button.disabled = true;

                const select =
                    card.querySelector(
                        ".voice-select"
                    );

                select.disabled = true;

                if (status) {
                    status.textContent =
                        "● Starting preparation…";

                    status.className =
                        "prep-status preparing";
                }

                card.dataset.state =
                    "starting";

                try {

                    const response =
                        await fetch(
                            "/prepare-book",
                            {
                                method: "POST",
                                headers: {
                                    "Content-Type":
                                        "application/json"
                                },
                                body: JSON.stringify(
                                    {
                                        comic,
                                        voice
                                    }
                                )
                            }
                        );

                    const data =
                        await response.json();

                    if (
                        !response.ok
                        ||
                        !data.ok
                    ) {
                        throw new Error(
                            data.error
                            ||
                            "Preparation failed to start"
                        );
                    }

                    if (status) {
                        status.textContent =
                            `● Starting · ${
                                data.voice_label
                                ||
                                voice
                            }`;
                    }

                    setTimeout(
                        () =>
                            refreshPreparationCard(
                                card
                            ),
                        500
                    );

                } catch (error) {

                    button.disabled =
                        false;

                    select.disabled =
                        false;

                    card.dataset.state =
                        "error";

                    if (status) {
                        status.textContent =
                            `● Error · ${
                                error.message
                            }`;

                        status.className =
                            "prep-status error";
                    }
                }
            }
        );
    }
);


refreshPreparationCards();

setInterval(
    refreshPreparationCards,
    1500
);

</script>

</body>
</html>
"""

                body = library_html.encode()
            else:
                body = HTML.encode()

            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/html; charset=utf-8",
            )
            self.send_header(
                "Content-Length",
                str(len(body)),
            )
            self.end_headers()

            self.wfile.write(body)
            return

        if parsed.path == "/prepare":
            args = parse_qs(parsed.query)

            comic = args.get(
                "comic",
                ["example.cbz"],
            )[0]

            if Path(comic).name != comic:
                self.send_json(
                    {"ok": False, "error": "Invalid comic filename"},
                    400,
                )
                return

            comic_file = ROOT / "comics" / comic

            if not comic_file.is_file():
                self.send_json(
                    {"ok": False, "error": "Comic not found"},
                    404,
                )
                return

            comic_id = comic_file.stem

            try:
                page = int(args.get("page", [""])[0])
            except ValueError:
                self.send_json(
                    {"ok": False, "error": "Invalid page number"},
                    400,
                )
                return

            if page < 1:
                self.send_json(
                    {"ok": False, "error": "Invalid page number"},
                    400,
                )
                return

            image_jpg = ROOT / "pages" / comic_id / f"comic-{page:05d}.jpg"
            image_png = ROOT / "pages" / comic_id / f"comic-{page:05d}.png"
            wav = ROOT / "cache" / comic_id / f"comic-{page:05d}-onyx.wav"
            silent = ROOT / "cache" / comic_id / f"comic-{page:05d}-silent.flag"

            if (
                (image_jpg.exists() or image_png.exists())
                and (wav.exists() or silent.exists())
            ):
                self.send_json({
                    "ok": True,
                    "page": page,
                    "cached": True,
                    "silent": silent.exists(),
                })
                return

            env = os.environ.copy()
            env["KAYOCK_PREPARE_ONLY"] = "1"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(CODE_ROOT / "test" / "read-page.py"),
                    str(page),
                    comic,
                ],
                cwd=str(ROOT),
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=180,
            )

            if proc.returncode != 0:
                self.send_json({
                    "ok": False,
                    "page": page,
                    "error": proc.stderr.strip() or proc.stdout.strip(),
                }, 500)
                return

            if "marked as silent page" in proc.stdout:
                silent.parent.mkdir(parents=True, exist_ok=True)
                silent.write_text("No readable comic text found\n")
            elif wav.exists():
                silent.unlink(missing_ok=True)

            self.send_json({
                "ok": True,
                "page": page,
                "cached": False,
                "silent": silent.exists(),
            })
            return

        super().do_GET()

def parse_traffic_light_meta_from_log(log_path):
    try:
        lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        line = line.strip()
        if line.startswith("TRAFFIC_LIGHT_META="):
            try:
                value = json.loads(line.split("=", 1)[1])
                if isinstance(value, dict):
                    return value
            except (ValueError, TypeError):
                continue
    return {}


def main():
    handler = partial(Handler, directory=str(ROOT))
    print(f"Kayock Comic Reader: http://{HOST}:{PORT}")
    with ThreadingHTTPServer((HOST, PORT), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
