#!/usr/bin/env python3
"""Comic Reader ↔ Kayock GPU Traffic Light bridge.

Orchestration only: request → wait → (caller processes on :8011) → release.

Does NOT alter COMIC_VL_* routing, n_gpu_layers, or model state.
Does NOT perform live GPU model handoff.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / "comic_vl.env"
_TL_ROOT = Path(os.environ.get("COMIC_GPU_TRAFFIC_LIGHT_ROOT", "gpu-traffic-light")).expanduser()

LOG = logging.getLogger("comic.traffic_light")


class TrafficLightError(Exception):
    """Base error for Traffic Light orchestration."""


class TrafficLightUnavailable(TrafficLightError):
    """Traffic Light API/service cannot be reached (fail-closed default)."""


class TrafficLightTimeout(TrafficLightError):
    """Queued request timed out before grant."""


class TrafficLightDenied(TrafficLightError):
    """Request completed without a grant (cancelled/failed/etc)."""


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def _truthy(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return float(raw)


@dataclass(frozen=True)
class TrafficLightConfig:
    enabled: bool
    fail_open: bool
    base_url: str
    wait_timeout: float | None
    heartbeat_seconds: float
    app: str = "comic-reader"
    resource: str = "qwen-vl"


def load_traffic_light_config() -> TrafficLightConfig:
    _load_env_file(ENV_FILE)
    timeout_raw = os.environ.get("COMIC_GPU_TRAFFIC_LIGHT_WAIT_TIMEOUT")
    wait_timeout: float | None
    if timeout_raw is None or not str(timeout_raw).strip():
        wait_timeout = None
    else:
        wait_timeout = float(timeout_raw)
        if wait_timeout <= 0:
            wait_timeout = None

    return TrafficLightConfig(
        enabled=_truthy(os.environ.get("COMIC_GPU_TRAFFIC_LIGHT_ENABLED"), False),
        fail_open=_truthy(os.environ.get("COMIC_GPU_TRAFFIC_LIGHT_FAIL_OPEN"), False),
        base_url=(
            os.environ.get("COMIC_GPU_TRAFFIC_LIGHT_URL")
            or "http://127.0.0.1:8791"
        ).rstrip("/"),
        wait_timeout=wait_timeout,
        heartbeat_seconds=_float_env("COMIC_GPU_TRAFFIC_LIGHT_HEARTBEAT", 15.0),
    )


def priority_for_comic_operation(operation: str) -> str:
    """Map Comic Reader operations to Traffic Light priority strings."""
    key = (operation or "").strip().lower().replace("-", "_").replace(" ", "_")
    interactive = {
        "respider_page",
        "respider_normal",
        "manual_respider",
        "manual_normal",
        "respider_spread",
        "respider_as_spread",
        "manual_spread",
        "single_page",
        "interactive",
        "cli_page",
        "normal",  # UI mode normal with --page
        "spread",  # UI mode spread with --page
    }
    background = {
        "whole_book",
        "batch",
        "prepare_comic",
        "background",
        "maintenance",
        "auto",  # whole-book default mode without --page
    }
    if key in interactive:
        return "interactive"
    if key in background:
        return "background"
    return "normal"


def priority_for_spider_run(*, page: int | None, mode: str) -> tuple[str, str]:
    """Return (priority, operation_label) for a spider_book main() invocation."""
    if page is not None:
        mode_l = (mode or "auto").lower()
        if mode_l == "spread":
            return "interactive", "respider_as_spread"
        if mode_l == "normal":
            return "interactive", "respider_page"
        return "interactive", "single_page"
    return "background", "whole_book"


@dataclass
class GpuLease:
    request_id: str
    priority: str
    app: str
    resource: str
    bypassed: bool = False
    status: str = "granted"

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "priority": self.priority,
            "app": self.app,
            "resource": self.resource,
            "bypassed": self.bypassed,
            "status": self.status,
        }


def _ensure_tl_path() -> None:
    root = str(_TL_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def _make_client(cfg: TrafficLightConfig):
    _ensure_tl_path()
    try:
        from traffic_light.client import TrafficLightClient
    except ImportError as exc:
        raise TrafficLightUnavailable(
            "GPU Traffic Light unavailable — Comic Reader did not begin VL "
            f"processing. (client import failed: {exc})"
        ) from exc

    runtime = (
        Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        / "gpu-traffic-light"
    )
    return TrafficLightClient(
        cfg.base_url,
        owner_lock_path=str(runtime / "gpu.owner.lock"),
        timeout=max(30.0, (cfg.wait_timeout or 30.0) + 5.0),
    )


def _log(msg: str) -> None:
    print(msg, flush=True)
    LOG.info(msg)


@contextmanager
def acquire_gpu_slot(
    *,
    priority: str = "interactive",
    operation: str = "",
    app: str | None = None,
    resource: str | None = None,
    config: TrafficLightConfig | None = None,
    client=None,
) -> Iterator[GpuLease]:
    """Acquire exclusive logical GPU ownership for one page-level VL operation.

    Guarantees release on success, exception, or cancellation of the with-block.
    """
    cfg = config or load_traffic_light_config()
    app_name = app or cfg.app
    resource_name = resource or cfg.resource
    prio = (priority or priority_for_comic_operation(operation) or "normal").lower()

    if not cfg.enabled:
        _log(
            "[traffic-light] DISABLED — bypassing arbitration "
            "(COMIC_GPU_TRAFFIC_LIGHT_ENABLED=0)"
        )
        yield GpuLease(
            request_id="disabled",
            priority=prio,
            app=app_name,
            resource=resource_name,
            bypassed=True,
            status="bypassed",
        )
        return

    tl_client = client
    own_client = False
    if tl_client is None:
        try:
            tl_client = _make_client(cfg)
            own_client = True
        except TrafficLightUnavailable:
            if cfg.fail_open:
                _log(
                    "[traffic-light] FAIL-OPEN — arbitration bypassed "
                    "(COMIC_GPU_TRAFFIC_LIGHT_FAIL_OPEN=1); "
                    "Traffic Light client unavailable"
                )
                yield GpuLease(
                    request_id="fail-open",
                    priority=prio,
                    app=app_name,
                    resource=resource_name,
                    bypassed=True,
                    status="bypassed",
                )
                return
            raise

    lease: GpuLease | None = None
    stop_heartbeat = threading.Event()
    heartbeat_thread: threading.Thread | None = None
    flock = None

    try:
        _log(
            f"[traffic-light] request comic-reader/{resource_name} "
            f"priority={prio}"
            + (f" operation={operation}" if operation else "")
        )
        _log("[traffic-light] waiting")

        try:
            resp = tl_client.request(
                app=app_name,
                resource=resource_name,
                priority=prio,
                timeout_seconds=cfg.wait_timeout,
                wait=True,
            )
        except Exception as exc:
            # urllib / ClientError / connection failures
            msg = str(exc)
            if cfg.fail_open:
                _log(
                    "[traffic-light] FAIL-OPEN — arbitration bypassed after "
                    f"request error: {msg}"
                )
                yield GpuLease(
                    request_id="fail-open",
                    priority=prio,
                    app=app_name,
                    resource=resource_name,
                    bypassed=True,
                    status="bypassed",
                )
                return
            raise TrafficLightUnavailable(
                "GPU Traffic Light unavailable — Comic Reader did not begin VL "
                f"processing. ({msg})"
            ) from exc

        req = resp.get("request") if isinstance(resp, dict) else None
        if not isinstance(req, dict):
            # LocalClient returns the request dict directly
            req = resp if isinstance(resp, dict) else {}

        status = str(req.get("status") or "")
        request_id = str(req.get("request_id") or "")

        if status == "timed_out":
            raise TrafficLightTimeout(
                f"GPU Traffic Light wait timed out (request {request_id or 'unknown'})"
            )
        if status != "granted":
            raise TrafficLightDenied(
                f"GPU Traffic Light did not grant ownership "
                f"(status={status}, request={request_id or 'unknown'})"
            )

        lease = GpuLease(
            request_id=request_id,
            priority=prio,
            app=app_name,
            resource=resource_name,
            bypassed=False,
            status="granted",
        )
        _log(f"[traffic-light] granted {request_id}")
        # Machine-readable marker for viewer log parsers.
        _log(f"TRAFFIC_LIGHT_META={json.dumps(lease.to_dict(), separators=(',', ':'))}")

        # Best-effort crash-safe flock (optional).
        try:
            from traffic_light.lock import FlockLock

            lock_path = getattr(tl_client, "owner_lock_path", None)
            if lock_path:
                flock = FlockLock(lock_path)
                flock.acquire(blocking=False)
        except Exception:
            flock = None

        def _heartbeat_loop() -> None:
            while not stop_heartbeat.wait(cfg.heartbeat_seconds):
                try:
                    tl_client.heartbeat(request_id)
                except Exception:
                    # Do not kill work on a late heartbeat; flock/process is authoritative.
                    pass

        if cfg.heartbeat_seconds > 0:
            heartbeat_thread = threading.Thread(
                target=_heartbeat_loop,
                name="comic-tl-heartbeat",
                daemon=True,
            )
            heartbeat_thread.start()

        yield lease

    finally:
        stop_heartbeat.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1.0)
        # Logical release before flock drop (avoid OWNER_DIED race).
        if lease is not None and not lease.bypassed and lease.request_id not in {
            "",
            "disabled",
            "fail-open",
        }:
            try:
                tl_client.release(lease.request_id)
                _log(f"[traffic-light] released {lease.request_id}")
            except Exception as exc:
                # Duplicate release / already released must not crash cleanup.
                _log(
                    f"[traffic-light] release note for {lease.request_id}: {exc}"
                )
        if flock is not None:
            try:
                flock.release()
            except Exception:
                pass


def smoke_request_release(
    operation: str = "manual_respider",
    hold_seconds: float = 0.5,
) -> dict:
    """Harmless acquire/hold/release smoke (no VL processing)."""
    priority = priority_for_comic_operation(operation)
    with acquire_gpu_slot(priority=priority, operation=operation) as lease:
        time.sleep(hold_seconds)
        return {"ok": True, **lease.to_dict(), "released": True}


# Back-compat aliases used by earlier smoke wiring
def comic_reader_client(base_url: str | None = None):
    cfg = load_traffic_light_config()
    if base_url:
        cfg = TrafficLightConfig(
            enabled=cfg.enabled,
            fail_open=cfg.fail_open,
            base_url=base_url.rstrip("/"),
            wait_timeout=cfg.wait_timeout,
            heartbeat_seconds=cfg.heartbeat_seconds,
            app=cfg.app,
            resource=cfg.resource,
        )
    return _make_client(cfg)


def request_for_operation(operation: str, *, hold_seconds: float | None = None, **kwargs):
    if hold_seconds is None:
        hold_seconds = 0.0
    return smoke_request_release(operation, hold_seconds=hold_seconds)
