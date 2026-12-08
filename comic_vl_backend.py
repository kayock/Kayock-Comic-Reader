#!/usr/bin/env python3
"""Kayock Comic Reader vision-language backend abstraction.

Option A (default): dedicated localhost llama-server for VL, isolated
from the Cursor/Cline text model on :8001.

Option B (handoff): intentionally refuses to run unless explicitly
enabled AND restoration credentials/commands are configured — Comic
Reader must never leave the machine stuck in VL mode.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from comic_vl_config import ComicVLConfig, load_config, re_sub_alnum


CLINE_TEXT_PORT = 8001


@dataclass
class VisionStatus:
    state: str  # ready | unavailable | wrong_model | handoff_required | starting
    endpoint: str
    expected_model: str
    actual_model: Optional[str]
    connection: str
    detail: str
    mode: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "label": self.label(),
            "endpoint": self.endpoint,
            "expected_model": self.expected_model,
            "actual_model": self.actual_model,
            "connection": self.connection,
            "detail": self.detail,
            "mode": self.mode,
        }

    def label(self) -> str:
        if self.state == "ready":
            return "Ready — Qwen VL"
        if self.state == "wrong_model":
            return "Wrong model"
        if self.state == "handoff_required":
            return "Handoff required"
        if self.state == "starting":
            return "Starting…"
        return "Unavailable"


def _fetch_models(url: str, timeout: float = 3.0) -> dict[str, Any]:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _flatten_models(payload: dict[str, Any]) -> str:
    return re.sub(
        r"[^a-z0-9]+",
        "",
        json.dumps(payload).lower(),
    )


def _first_model_id(payload: dict[str, Any]) -> Optional[str]:
    data = payload.get("data")
    if isinstance(data, list) and data:
        item = data[0]
        if isinstance(item, dict):
            return str(item.get("id") or item.get("model") or "")
    models = payload.get("models")
    if isinstance(models, list) and models:
        item = models[0]
        if isinstance(item, dict):
            return str(item.get("name") or item.get("model") or "")
    return None


def model_matches(payload: dict[str, Any], expected: str) -> bool:
    token = re_sub_alnum(expected)
    if not token:
        return False
    return token in _flatten_models(payload)


def probe_endpoint(
    config: Optional[ComicVLConfig] = None,
) -> VisionStatus:
    config = config or load_config()
    endpoint = config.base_url
    expected = config.model_identity

    try:
        payload = _fetch_models(config.models_url, timeout=3.0)
    except urllib.error.URLError as exc:
        return VisionStatus(
            state="unavailable",
            endpoint=endpoint,
            expected_model=expected,
            actual_model=None,
            connection="unreachable",
            detail=f"Connection failed: {exc}",
            mode=config.mode,
        )
    except Exception as exc:
        return VisionStatus(
            state="unavailable",
            endpoint=endpoint,
            expected_model=expected,
            actual_model=None,
            connection="error",
            detail=f"Probe error: {exc}",
            mode=config.mode,
        )

    actual = _first_model_id(payload)

    if model_matches(payload, expected):
        return VisionStatus(
            state="ready",
            endpoint=endpoint,
            expected_model=expected,
            actual_model=actual,
            connection="ok",
            detail="Expected VL model is serving.",
            mode=config.mode,
        )

    # Explicitly reject a Cline-style text model if someone pointed
    # Comic Reader at :8001 by mistake.
    flat = _flatten_models(payload)
    if "qwen35" in flat or "qwen3.5" in flat.replace("35", "3.5"):
        detail = (
            "Endpoint is reachable but serving a text model, "
            "not the expected Qwen VL vision model."
        )
    else:
        detail = (
            "Endpoint reachable but expected VL identity "
            f"{expected!r} was not found."
        )

    return VisionStatus(
        state="wrong_model",
        endpoint=endpoint,
        expected_model=expected,
        actual_model=actual,
        connection="ok",
        detail=detail,
        mode=config.mode,
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _read_pid(pid_file: Path) -> Optional[int]:
    if not pid_file.is_file():
        return None
    try:
        return int(pid_file.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _acquire_lock(lock_file: Path):
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_file.open("a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def start_dedicated_server(
    config: Optional[ComicVLConfig] = None,
) -> VisionStatus:
    config = config or load_config()

    if config.mode != "dedicated":
        return VisionStatus(
            state="unavailable",
            endpoint=config.base_url,
            expected_model=config.model_identity,
            actual_model=None,
            connection="n/a",
            detail=(
                f"Autostart only supported for COMIC_VL_MODE=dedicated "
                f"(current={config.mode})."
            ),
            mode=config.mode,
        )

    if config.port == CLINE_TEXT_PORT:
        return VisionStatus(
            state="unavailable",
            endpoint=config.base_url,
            expected_model=config.model_identity,
            actual_model=None,
            connection="refused",
            detail=(
                f"Refusing to bind Comic Reader VL to port "
                f"{CLINE_TEXT_PORT} (Cursor/Cline text endpoint)."
            ),
            mode=config.mode,
        )

    if not config.llama_server.is_file():
        return VisionStatus(
            state="unavailable",
            endpoint=config.base_url,
            expected_model=config.model_identity,
            actual_model=None,
            connection="n/a",
            detail=f"llama-server binary missing: {config.llama_server}",
            mode=config.mode,
        )

    if not config.model_path.is_file():
        return VisionStatus(
            state="unavailable",
            endpoint=config.base_url,
            expected_model=config.model_identity,
            actual_model=None,
            connection="n/a",
            detail=f"VL model file missing: {config.model_path}",
            mode=config.mode,
        )

    if not config.mmproj_path.is_file():
        return VisionStatus(
            state="unavailable",
            endpoint=config.base_url,
            expected_model=config.model_identity,
            actual_model=None,
            connection="n/a",
            detail=f"VL mmproj file missing: {config.mmproj_path}",
            mode=config.mode,
        )

    lock = _acquire_lock(config.lock_file)
    try:
        current = probe_endpoint(config)
        if current.state == "ready":
            return current

        existing = _read_pid(config.pid_file)
        if existing and _pid_alive(existing):
            # Server process exists; wait for readiness.
            return _wait_ready(config, timeout=180)

        config.pid_file.parent.mkdir(parents=True, exist_ok=True)
        config.log_file.parent.mkdir(parents=True, exist_ok=True)

        cmd = [
            str(config.llama_server),
            "--model",
            str(config.model_path),
            "--mmproj",
            str(config.mmproj_path),
            "--host",
            config.host,
            "--port",
            str(config.port),
            "--ctx-size",
            str(config.ctx_size),
            "--n-gpu-layers",
            str(config.n_gpu_layers),
            "--image-min-tokens",
            str(config.image_min_tokens),
            "--jinja",
            # Keep projector on CPU when GPU layers are zero so we do
            # not steal VRAM from the Cline text model.
            "--no-mmproj-offload"
            if config.n_gpu_layers <= 0
            else "--mmproj-offload",
        ]

        print(
            "Starting dedicated Comic Reader VL server: "
            f"{config.base_url} model={config.model_path.name} "
            f"n_gpu_layers={config.n_gpu_layers}",
            flush=True,
        )

        log_handle = config.log_file.open("ab")
        process = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        config.pid_file.write_text(
            str(process.pid) + "\n",
            encoding="utf-8",
        )

        return _wait_ready(config, timeout=300)
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def _wait_ready(
    config: ComicVLConfig,
    timeout: float = 180,
) -> VisionStatus:
    deadline = time.time() + timeout
    last = probe_endpoint(config)

    while time.time() < deadline:
        last = probe_endpoint(config)
        if last.state == "ready":
            return last
        if last.state == "wrong_model":
            return last
        time.sleep(2)

    return VisionStatus(
        state="unavailable",
        endpoint=config.base_url,
        expected_model=config.model_identity,
        actual_model=last.actual_model,
        connection=last.connection,
        detail=(
            "Dedicated VL server did not become ready in time. "
            f"Last status: {last.detail}"
        ),
        mode=config.mode,
    )


def stop_dedicated_server(
    config: Optional[ComicVLConfig] = None,
) -> None:
    config = config or load_config()
    pid = _read_pid(config.pid_file)
    if not pid:
        return
    if not _pid_alive(pid):
        config.pid_file.unlink(missing_ok=True)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.time() + 20
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.5)
    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    config.pid_file.unlink(missing_ok=True)


def ensure_vision_backend(
    config: Optional[ComicVLConfig] = None,
) -> VisionStatus:
    """Ensure the configured VL backend is ready for spider work.

    Never loads/unloads the Cursor/Cline text model on :8001.
    """

    config = config or load_config()

    if config.mode == "handoff":
        status = VisionStatus(
            state="handoff_required",
            endpoint=config.base_url,
            expected_model=config.model_identity,
            actual_model=None,
            connection="n/a",
            detail=(
                "COMIC_VL_MODE=handoff is not enabled for automatic "
                "use: Lemonade API credentials required for guaranteed "
                "text-model restore are not available to Comic Reader. "
                "Use COMIC_VL_MODE=dedicated (default) instead."
            ),
            mode=config.mode,
        )
        raise RuntimeError(_format_status_error(status))

    status = probe_endpoint(config)
    if status.state == "ready":
        return status

    if (
        config.mode == "dedicated"
        and config.autostart
        and status.state in {"unavailable", "wrong_model"}
    ):
        # wrong_model on our dedicated port usually means a stale process;
        # only autostart when unreachable, otherwise surface the mismatch.
        if status.state == "unavailable":
            status = start_dedicated_server(config)
            if status.state == "ready":
                return status

    raise RuntimeError(_format_status_error(status))


def _format_status_error(status: VisionStatus) -> str:
    return (
        "Comic Reader vision backend not ready.\n"
        f"  mode: {status.mode}\n"
        f"  endpoint: {status.endpoint}\n"
        f"  expected_model: {status.expected_model}\n"
        f"  actual_model: {status.actual_model!r}\n"
        f"  connection: {status.connection}\n"
        f"  state: {status.state}\n"
        f"  detail: {status.detail}"
    )


def apply_spider_endpoints(spider_module, config: Optional[ComicVLConfig] = None):
    """Point spider_book API globals at the configured VL endpoint."""

    config = config or load_config()
    spider_module.API = config.chat_completions_url
    spider_module.MODELS_API = config.models_url
    return config
