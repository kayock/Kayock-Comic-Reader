"""One-at-a-time movie rendering for the local Comic Reader viewer."""
from functools import partial
from pathlib import Path
import re
import shutil
import tempfile
import threading
from uuid import uuid4

from video_export import prepared_pages, render


class VideoJobs:
    def __init__(self):
        self._jobs = {}
        self._lock = threading.Lock()
        self._workdir = None

    def start(self, root, comic):
        if not shutil.which("ffmpeg"):
            raise ValueError("Install FFmpeg to export an MP4.")
        pages = prepared_pages(root, comic)
        with self._lock:
            for job_id, job in self._jobs.items():
                if job["state"] == "running":
                    if job["comic"] == comic:
                        return job_id
                    raise ValueError("Another comic is already exporting. Try again when it finishes.")
            while len(self._jobs) >= 4:
                old_id = next(iter(self._jobs))
                self._jobs.pop(old_id)
                self._output(old_id).unlink(missing_ok=True)
            if self._workdir is None:
                self._workdir = tempfile.TemporaryDirectory(prefix="kayock-reader-video-")
            job_id = uuid4().hex
            self._jobs[job_id] = dict(comic=comic, state="running", current=0, total=len(pages))
            worker = threading.Thread(target=self._run, args=(job_id, pages), daemon=True)
            worker.start()
            return job_id

    def _output(self, job_id):
        return Path(self._workdir.name) / (job_id + ".mp4")

    def _progress(self, job_id, current, total):
        with self._lock:
            self._jobs[job_id].update(current=current, total=total)

    def _run(self, job_id, pages):
        try:
            render(pages, self._output(job_id), partial(self._progress, job_id))
        except (ValueError, OSError, RuntimeError) as exc:
            # Keep diagnostics local. Do not return filesystem paths to clients.
            import logging
            logging.getLogger(__name__).error("MP4 export %s failed: %s", job_id, exc)
            with self._lock:
                self._jobs[job_id].update(
                    state="error", error="Video rendering failed. Check the reader server log."
                )
        else:
            with self._lock:
                self._jobs[job_id].update(state="ready")

    def status(self, job_id):
        if not re.fullmatch("[0-9a-f]{32}", job_id):
            return None
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def open_download(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["state"] != "ready":
                return None
            try:
                return self._output(job_id).open("rb"), Path(job["comic"]).stem + ".mp4"
            except OSError:
                return None
