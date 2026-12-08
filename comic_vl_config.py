#!/usr/bin/env python3
"""Central configuration for Kayock Comic Reader vision backend.

Environment variables (all optional):

  COMIC_VL_MODE          dedicated | external | handoff
  COMIC_VL_BASE_URL      e.g. http://127.0.0.1:8011
  COMIC_VL_HOST          bind/listen host (dedicated), default 127.0.0.1
  COMIC_VL_PORT          dedicated listen port, default 8011
  COMIC_VL_MODEL         expected model identity substring for readiness
  COMIC_VL_MODEL_PATH    path to VL GGUF
  COMIC_VL_MMPROJ_PATH   path to multimodal projector GGUF
  COMIC_VL_AUTOSTART     1/0 — start dedicated server if missing
  COMIC_VL_N_GPU_LAYERS  GPU layers for dedicated server (0 = CPU, safe vs Cline)
  COMIC_VL_CTX_SIZE      context size
  COMIC_VL_IMAGE_MIN_TOKENS
  COMIC_VL_LLAMA_SERVER  path to llama-server binary
  COMIC_VL_PID_FILE      pid file for dedicated instance
  COMIC_VL_LOG_FILE      log file for dedicated instance

Traffic Light orchestration (see gpu_traffic_light_bridge.py / comic_vl.env):
  COMIC_GPU_TRAFFIC_LIGHT_ENABLED
  COMIC_GPU_TRAFFIC_LIGHT_URL
  COMIC_GPU_TRAFFIC_LIGHT_FAIL_OPEN
  COMIC_GPU_TRAFFIC_LIGHT_WAIT_TIMEOUT
  COMIC_GPU_TRAFFIC_LIGHT_HEARTBEAT

Optional dotenv-style file (does not override existing env):
  comic_vl.env in the configured reader library
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(os.environ.get("KAYOCK_READER_ROOT", Path(__file__).resolve().parent))
ENV_FILE = ROOT / "comic_vl.env"

DEFAULT_MODEL_DIR = ROOT / "models" / "qwen3-vl-8b"
DEFAULT_MODEL_PATH = (
    DEFAULT_MODEL_DIR / "Qwen3VL-8B-Instruct-Q4_K_M.gguf"
)
DEFAULT_MMPROJ_PATH = (
    DEFAULT_MODEL_DIR / "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf"
)
DEFAULT_LLAMA_SERVER = Path("llama-server")

# Historical readiness token used by spider_book.api_ready().
DEFAULT_MODEL_IDENTITY = "qwen3vl8b"

# Prefer an unused localhost port; never default to Cline's :8001.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8011


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return

    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def _truthy(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return int(raw)


@dataclass(frozen=True)
class ComicVLConfig:
    mode: str
    host: str
    port: int
    base_url: str
    model_identity: str
    model_path: Path
    mmproj_path: Path
    autostart: bool
    n_gpu_layers: int
    ctx_size: int
    image_min_tokens: int
    llama_server: Path
    pid_file: Path
    log_file: Path
    lock_file: Path

    @property
    def chat_completions_url(self) -> str:
        return self.base_url.rstrip("/") + "/v1/chat/completions"

    @property
    def models_url(self) -> str:
        return self.base_url.rstrip("/") + "/v1/models"

    def identity_token(self) -> str:
        return re_sub_alnum(self.model_identity)


def re_sub_alnum(value: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "", value.lower())


def load_config() -> ComicVLConfig:
    _load_env_file(ENV_FILE)

    mode = (
        os.environ.get("COMIC_VL_MODE", "dedicated")
        .strip()
        .lower()
        or "dedicated"
    )

    if mode not in {"dedicated", "external", "handoff"}:
        raise RuntimeError(
            f"Invalid COMIC_VL_MODE={mode!r}; "
            "expected dedicated|external|handoff"
        )

    host = (
        os.environ.get("COMIC_VL_HOST", DEFAULT_HOST).strip()
        or DEFAULT_HOST
    )
    port = _int_env("COMIC_VL_PORT", DEFAULT_PORT)

    base_url = os.environ.get("COMIC_VL_BASE_URL", "").strip()
    if not base_url:
        base_url = f"http://{host}:{port}"

    model_identity = (
        os.environ.get("COMIC_VL_MODEL", DEFAULT_MODEL_IDENTITY).strip()
        or DEFAULT_MODEL_IDENTITY
    )

    model_path = Path(
        os.environ.get(
            "COMIC_VL_MODEL_PATH",
            str(DEFAULT_MODEL_PATH),
        )
    ).expanduser()

    mmproj_path = Path(
        os.environ.get(
            "COMIC_VL_MMPROJ_PATH",
            str(DEFAULT_MMPROJ_PATH),
        )
    ).expanduser()

    llama_server = Path(
        os.environ.get(
            "COMIC_VL_LLAMA_SERVER",
            str(DEFAULT_LLAMA_SERVER),
        )
    ).expanduser()

    runtime_dir = ROOT / "runtime" / "comic-vl"
    pid_file = Path(
        os.environ.get(
            "COMIC_VL_PID_FILE",
            str(runtime_dir / "llama-server.pid"),
        )
    ).expanduser()
    log_file = Path(
        os.environ.get(
            "COMIC_VL_LOG_FILE",
            str(runtime_dir / "llama-server.log"),
        )
    ).expanduser()
    lock_file = runtime_dir / "comic-vl.lock"

    return ComicVLConfig(
        mode=mode,
        host=host,
        port=port,
        base_url=base_url.rstrip("/"),
        model_identity=model_identity,
        model_path=model_path,
        mmproj_path=mmproj_path,
        autostart=_truthy(
            os.environ.get("COMIC_VL_AUTOSTART"),
            default=True,
        ),
        n_gpu_layers=_int_env("COMIC_VL_N_GPU_LAYERS", 0),
        ctx_size=_int_env("COMIC_VL_CTX_SIZE", 4096),
        image_min_tokens=_int_env(
            "COMIC_VL_IMAGE_MIN_TOKENS",
            1024,
        ),
        llama_server=llama_server,
        pid_file=pid_file,
        log_file=log_file,
        lock_file=lock_file,
    )
