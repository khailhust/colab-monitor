# Copyright (c) 2026 khai.le (khailhust)
# SPDX-License-Identifier: MIT
"""Shared telemetry collector, watchdog, and controller for Google Colab runtimes."""

from __future__ import annotations

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import mimetypes
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
from typing import Any
from urllib.parse import quote, urlparse
import uuid

from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    Shape,
    TooManyAssignmentsError,
)
from colab_cli.commands.session import resolve_runtime_options
from colab_cli.common import state
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState
from colab_cli.utils import get_status_code
import requests
import websocket

logger = logging.getLogger("colab-monitor")

GIB = 1024 ** 3
MAX_HISTORY = 3600
MAX_EVENTS = 60
MAX_INLINE_DOWNLOAD_BYTES = 150 * 1024 * 1024
MAX_PREVIEW_BYTES = 256 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_APP_DOWNLOAD_BYTES = 8 * 1024 * 1024
PROTECTED_PROCESS_MARKERS = (
    "jupyter-server",
    "colab-fileshim",
    "/opt/google/drive/drive",
    "/tools/node/bin/node /datalab",
    "/sbin/init",
)
ROOT_DIR = Path(__file__).resolve().parent
STATIC_DIR = ROOT_DIR / "static"

DEFAULT_UI_PREFS: dict[str, Any] = {
    "theme": "auto",  # "auto" | "dark" | "light"
    "lang": "vi",     # "vi" | "en"
    "time_window": 300,
    "smooth_mode": "ema_soft",
    "auto_zoom_y": False,
    "alerts_enabled": False,
    "pinned_logs": {},
}


def _strip_xssi(text: str) -> str:
    if text.startswith(")]}'\n"):
        return text[5:]
    if text.startswith(")]}'"):
        return text[4:].lstrip("\r\n")
    return text


def _bytes_to_gib(val: int | float | None) -> float:
    if not val:
        return 0.0
    return round(float(val) / GIB, 2)


def _local_date_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _build_colab_url(endpoint: str) -> str:
    host_clean = "https://colab.research.google.com"
    backend_path = f"/tun/m/{endpoint}"
    dbu_value = quote(backend_path, safe="")
    return f"{host_clean}/notebooks/empty.ipynb?dbu={dbu_value}#datalabBackendUrl={host_clean}{backend_path}"


class ColabTelemetryCollector:
    """Thread-safe poller, watchdog, and controller for Google Colab runtimes."""

    def __init__(self, default_interval: float = 3.0, data_dir: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        self._client_lock = threading.Lock()
        self._thread_local = threading.local()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._ready_event = threading.Event()

        self.data_dir = Path(data_dir) if data_dir else (ROOT_DIR / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.usage_history_path = self.data_dir / "usage_history.json"
        self.metrics_history_path = self.data_dir / "metrics_history.json"
        self.events_history_path = self.data_dir / "events_history.json"
        self.ui_prefs_path = self.data_dir / "ui_prefs.json"

        self.config: dict[str, Any] = self._load_config(default_interval)
        self.ui_prefs: dict[str, Any] = self._load_ui_prefs()
        self.usage_log: dict[str, Any] = self._load_usage_history()

        self.started_at: float = time.time()
        self.cu_baseline: float | None = None
        self._prev_balance: float | None = None
        self._idle_since: dict[str, float] = {}
        self._budget_triggered: bool = False
        self._prev_nb_states: dict[str, str] = {}
        self._alert_cooldowns: dict[str, float] = {}

        self._history: dict[str, deque[dict[str, Any]]] = self._load_metrics_history()
        self._cu_history: deque[dict[str, Any]] = deque(maxlen=MAX_HISTORY)
        self._events: deque[dict[str, Any]] = self._load_events_history()
        self._last_session_metrics: dict[str, dict[str, Any]] = {}
        self._last_status_cache: dict[str, tuple[float, Any]] = {}
        self._assignments_cache: dict[str, Any] = {}
        self._assignments_list: list[Any] = []
        self._assignments_fetched_at: float = 0.0
        self._history_save_counter: int = 0

        self._latest: dict[str, Any] = {
            "ok": False,
            "timestamp": None,
            "config": dict(self.config),
            "usage": None,
            "sessions": [],
            "history": {},
            "cu_history": [],
            "daily_history": [],
            "events": [],
            "error": "Initializing telemetry collector...",
        }
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _load_config(self, default_interval: float) -> dict[str, Any]:
        defaults = {
            "interval_sec": default_interval,
            "paused": False,
            "auto_stop_idle_min": 0,
            "budget_cap_cu": 0.0,
            "budget_auto_stop": False,
        }
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                defaults.update({k: v for k, v in loaded.items() if k in defaults})
            except Exception as exc:
                logger.warning("Failed to load config: %s", exc)
        return defaults

    def _save_config(self) -> None:
        try:
            self.config_path.write_text(json.dumps(self.config, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save config: %s", exc)

    def _load_ui_prefs(self) -> dict[str, Any]:
        prefs = dict(DEFAULT_UI_PREFS)
        if self.ui_prefs_path.exists():
            try:
                loaded = json.loads(self.ui_prefs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prefs.update({k: v for k, v in loaded.items() if k in prefs})
            except Exception as exc:
                logger.warning("Failed to load UI prefs: %s", exc)
        if not isinstance(prefs.get("pinned_logs"), dict):
            prefs["pinned_logs"] = {}
        return prefs

    def _save_ui_prefs(self) -> None:
        try:
            self.ui_prefs_path.write_text(json.dumps(self.ui_prefs, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save UI prefs: %s", exc)

    def get_ui_prefs(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.ui_prefs)

    def set_ui_prefs(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "theme" in updates and updates["theme"] in ("auto", "dark", "light"):
                self.ui_prefs["theme"] = updates["theme"]
            if "lang" in updates and updates["lang"] in ("vi", "en"):
                self.ui_prefs["lang"] = updates["lang"]
            if "time_window" in updates and updates["time_window"] is not None:
                self.ui_prefs["time_window"] = max(0, int(updates["time_window"]))
            if "smooth_mode" in updates and updates["smooth_mode"] in ("ema_soft", "ema_strong", "raw"):
                self.ui_prefs["smooth_mode"] = updates["smooth_mode"]
            if "auto_zoom_y" in updates and updates["auto_zoom_y"] is not None:
                self.ui_prefs["auto_zoom_y"] = bool(updates["auto_zoom_y"])
            if "alerts_enabled" in updates and updates["alerts_enabled"] is not None:
                self.ui_prefs["alerts_enabled"] = bool(updates["alerts_enabled"])
            if "pinned_logs" in updates and isinstance(updates["pinned_logs"], dict):
                self.ui_prefs["pinned_logs"] = dict(updates["pinned_logs"])
            self._save_ui_prefs()
            return dict(self.ui_prefs)

    def _load_usage_history(self) -> dict[str, Any]:
        if self.usage_history_path.exists():
            try:
                data = json.loads(self.usage_history_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("days"), dict):
                    return data
            except Exception as exc:
                logger.warning("Failed to load usage history: %s", exc)
        return {"days": {}}

    def _save_usage_history(self) -> None:
        try:
            days = self.usage_log.get("days", {})
            if len(days) > 45:
                for old_k in sorted(days.keys())[:-45]:
                    days.pop(old_k, None)
            self.usage_history_path.write_text(json.dumps(self.usage_log, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save usage history: %s", exc)

    def _load_metrics_history(self) -> dict[str, deque[dict[str, Any]]]:
        out: dict[str, deque[dict[str, Any]]] = {}
        if not self.metrics_history_path.exists():
            return out
        try:
            raw = json.loads(self.metrics_history_path.read_text(encoding="utf-8"))
            cutoff = time.time() - 6 * 3600
            for ep, pts in (raw or {}).items():
                filtered = []
                for p in pts or []:
                    try:
                        ts_val = datetime.fromisoformat(p["ts"]).timestamp()
                        if ts_val >= cutoff:
                            filtered.append(p)
                    except Exception:
                        continue
                if filtered:
                    out[ep] = deque(filtered[-MAX_HISTORY:], maxlen=MAX_HISTORY)
        except Exception as exc:
            logger.warning("Failed to load metrics history: %s", exc)
        return out

    def _save_metrics_history(self) -> None:
        try:
            payload = {ep: list(dq) for ep, dq in self._history.items() if dq}
            self.metrics_history_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save metrics history: %s", exc)

    def _get_http_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "http", None)
        if sess is None:
            sess = requests.Session()
            self._thread_local.http = sess
        return sess

    def _load_events_history(self) -> deque[dict[str, Any]]:
        dq: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
        if self.events_history_path.exists():
            try:
                rows = json.loads(self.events_history_path.read_text(encoding="utf-8"))
                for row in (rows or [])[:MAX_EVENTS]:
                    dq.append(row)
            except Exception as exc:
                logger.warning("Failed to load events history: %s", exc)
        return dq

    def _save_events_history(self) -> None:
        try:
            self.events_history_path.write_text(json.dumps(list(self._events), indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save events history: %s", exc)

    def _record_event(self, kind: str, message: str) -> None:
        with self._lock:
            self._events.appendleft({
                "ts": datetime.now(timezone.utc).isoformat(),
                "kind": kind,
                "message": message,
            })
            self._save_events_history()

    def _record_event_with_cooldown(self, key: str, kind: str, message: str, cooldown_sec: float = 120.0) -> None:
        now = time.time()
        last = self._alert_cooldowns.get(key, 0.0)
        if now - last >= cooldown_sec:
            self._alert_cooldowns[key] = now
            self._record_event(kind, message)

    def _update_daily_usage(self, balance: float, rate: float, accelerators: list[str]) -> None:
        today = _local_date_str()
        days = self.usage_log.setdefault("days", {})
        day = days.get(today)
        if not day:
            day = {
                "date": today,
                "start_balance": balance,
                "last_balance": balance,
                "burned": 0.0,
                "peak_rate": rate,
                "accelerators": [],
                "samples": 0,
            }
            days[today] = day

        if self._prev_balance is not None:
            delta = self._prev_balance - balance
            if 0 < delta < 100.0:
                day["burned"] = round(float(day.get("burned", 0.0)) + delta, 2)
        self._prev_balance = balance
        day["last_balance"] = balance
        day["peak_rate"] = round(max(float(day.get("peak_rate", 0.0)), rate), 2)
        day["samples"] = int(day.get("samples", 0)) + 1

        seen = set(day.get("accelerators") or [])
        for acc in accelerators:
            if acc and acc != "NONE":
                seen.add(acc)
        day["accelerators"] = sorted(seen)
        self._save_usage_history()

    def start(self, block_initial: bool = True) -> None:
        self._record_event("info", "Dashboard started and connected to Colab CLI.")
        if block_initial:
            self.refresh_once()
        self._thread.start()

    def ensure_ready(self, timeout_sec: float = 10.0) -> None:
        if self._ready_event.is_set():
            return
        self._wake_event.set()
        self._ready_event.wait(timeout=timeout_sec)

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self._save_metrics_history()
        self._save_events_history()

    def set_config(self, updates: dict[str, Any]) -> None:
        with self._lock:
            if "interval_sec" in updates and updates["interval_sec"] is not None:
                self.config["interval_sec"] = max(1.0, min(60.0, float(updates["interval_sec"])))
            if "paused" in updates and updates["paused"] is not None:
                self.config["paused"] = bool(updates["paused"])
            if "auto_stop_idle_min" in updates and updates["auto_stop_idle_min"] is not None:
                self.config["auto_stop_idle_min"] = max(0, min(240, int(updates["auto_stop_idle_min"])))
            if "budget_cap_cu" in updates and updates["budget_cap_cu"] is not None:
                self.config["budget_cap_cu"] = max(0.0, float(updates["budget_cap_cu"]))
                self._budget_triggered = False
            if "budget_auto_stop" in updates and updates["budget_auto_stop"] is not None:
                self.config["budget_auto_stop"] = bool(updates["budget_auto_stop"])
                self._budget_triggered = False
            self._save_config()
        self._wake_event.set()

    def reset_budget_baseline(self) -> dict[str, Any]:
        with self._lock:
            if self._prev_balance is not None:
                self.cu_baseline = self._prev_balance
            else:
                self.cu_baseline = None
            self._budget_triggered = False
            self._record_event("info", "CU burn baseline reset for the current session.")
        return self.refresh_once()

    def _proxy_request(
        self,
        url: str,
        token: str,
        path: str,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> requests.Response:
        req_params: dict[str, Any] = {
            "authuser": "0",
            "colab-runtime-proxy-token": token,
        }
        if params:
            req_params.update(params)
        headers = {
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        resp = self._get_http_session().request(
            method,
            url.rstrip("/") + path,
            params=req_params,
            headers=headers,
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp

    def _fetch_proxy_json(
        self,
        url: str,
        token: str,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> Any:
        try:
            resp = self._proxy_request(url, token, path, method="GET", params=params, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout):
            self._thread_local.http = None
            resp = self._proxy_request(url, token, path, method="GET", params=params, timeout=timeout)
        body = _strip_xssi(resp.text)
        return json.loads(body) if body else None

    def _collect_session_detail(self, assignment: Any, local_names: dict[str, str], now_iso: str) -> dict[str, Any]:
        ep = assignment.endpoint
        proxy_url = assignment.runtime_proxy_info.url
        proxy_token = assignment.runtime_proxy_info.token

        base: dict[str, Any] = {
            "endpoint": ep,
            "name": local_names.get(ep) or ep,
            "accelerator": assignment.accelerator.value,
            "variant": assignment.variant.name,
            "machine_shape": assignment.machine_shape.name,
            "proxy_url": proxy_url,
            "colab_url": _build_colab_url(ep),
            "resources": None,
            "notebooks": [],
            "runtime_status": None,
            "ping_ms": None,
            "idle_seconds": 0,
            "is_idle": False,
            "stale": False,
            "warnings": [],
        }

        now_ts = time.time()
        cached_status = self._last_status_cache.get(ep)
        need_status = cached_status is None or (now_ts - cached_status[0]) >= 15.0

        def _timed_resources():
            t_req = time.perf_counter()
            data = self._fetch_proxy_json(proxy_url, proxy_token, "/api/colab/resources", None, 6.0)
            return data, round((time.perf_counter() - t_req) * 1000)

        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_res = pool.submit(_timed_resources)
            fut_sess = pool.submit(self._fetch_proxy_json, proxy_url, proxy_token, "/api/sessions", None, 6.0)
            fut_stat = (
                pool.submit(self._fetch_proxy_json, proxy_url, proxy_token, "/api/status", None, 6.0)
                if need_status
                else None
            )

            gpu_util_max = 0.0
            try:
                raw_res, ping_ms = fut_res.result()
                base["ping_ms"] = ping_ms
                mem = raw_res.get("memory") or {}
                mem_total = int(mem.get("totalBytes") or 0)
                mem_free = int(mem.get("freeBytes") or 0)
                mem_used = max(0, mem_total - mem_free)

                disks = raw_res.get("disks") or []
                fs = (disks[0].get("filesystem") if disks else None) or {}
                disk_total = int(fs.get("totalBytes") or 0)
                disk_used = int(fs.get("usedBytes") or 0)

                gpus_out = []
                for gpu in raw_res.get("gpus") or []:
                    g_used = int(gpu.get("memoryUsedBytes") or 0)
                    g_total = int(gpu.get("memoryTotalBytes") or 0)
                    raw_g_util = float(gpu.get("gpuUtilization") or 0.0)
                    raw_m_util = float(gpu.get("memoryUtilization") or 0.0)
                    g_util = round(raw_g_util * 100, 1) if raw_g_util <= 1.0 else round(raw_g_util, 1)
                    m_util = round(raw_m_util * 100, 1) if raw_m_util <= 1.0 else round(raw_m_util, 1)
                    gpu_util_max = max(gpu_util_max, g_util)
                    gpus_out.append({
                        "name": gpu.get("name", "GPU"),
                        "used_bytes": g_used,
                        "total_bytes": g_total,
                        "used_gib": _bytes_to_gib(g_used),
                        "total_gib": _bytes_to_gib(g_total),
                        "pct": round((g_used / g_total) * 100, 1) if g_total else 0.0,
                        "gpu_util": g_util,
                        "mem_util": m_util,
                    })

                base["resources"] = {
                    "ram": {
                        "used_bytes": mem_used,
                        "total_bytes": mem_total,
                        "used_gib": _bytes_to_gib(mem_used),
                        "total_gib": _bytes_to_gib(mem_total),
                        "pct": round((mem_used / mem_total) * 100, 1) if mem_total else 0.0,
                    },
                    "disk": {
                        "label": fs.get("label", "kernel"),
                        "used_bytes": disk_used,
                        "total_bytes": disk_total,
                        "used_gib": _bytes_to_gib(disk_used),
                        "total_gib": _bytes_to_gib(disk_total),
                        "pct": round((disk_used / disk_total) * 100, 1) if disk_total else 0.0,
                    },
                    "gpus": gpus_out,
                }
                self._last_session_metrics[ep] = base["resources"]

                hist = self._history.setdefault(ep, deque(maxlen=MAX_HISTORY))
                primary_gpu = gpus_out[0] if gpus_out else None
                hist.append({
                    "ts": now_iso,
                    "ram_pct": base["resources"]["ram"]["pct"],
                    "ram_gib": base["resources"]["ram"]["used_gib"],
                    "disk_pct": base["resources"]["disk"]["pct"],
                    "disk_gib": base["resources"]["disk"]["used_gib"],
                    "gpu_pct": primary_gpu["pct"] if primary_gpu else 0.0,
                    "gpu_gib": primary_gpu["used_gib"] if primary_gpu else 0.0,
                    "gpu_util": primary_gpu["gpu_util"] if primary_gpu else 0.0,
                    "ping_ms": base["ping_ms"],
                })

                if base["resources"]["ram"]["pct"] >= 90.0:
                    self._record_event_with_cooldown(
                        f"ram_{ep}",
                        "warn",
                        f"[{base['accelerator']}] System RAM reached {base['resources']['ram']['pct']}% ({base['resources']['ram']['used_gib']} / {base['resources']['ram']['total_gib']} GiB).",
                    )
                if primary_gpu and primary_gpu["pct"] >= 95.0:
                    self._record_event_with_cooldown(
                        f"vram_{ep}",
                        "warn",
                        f"[{base['accelerator']}] GPU VRAM reached {primary_gpu['pct']}% ({primary_gpu['used_gib']} / {primary_gpu['total_gib']} GiB).",
                    )
            except Exception as exc:
                base["stale"] = True
                base["warnings"].append(f"resources: {exc}")
                if "401" in str(exc) or "403" in str(exc):
                    self._assignments_fetched_at = 0.0
                if ep in self._last_session_metrics:
                    base["resources"] = self._last_session_metrics[ep]

            sessions_ok = False
            try:
                sess_list = fut_sess.result() or []
                sessions_ok = True
                base["notebooks"] = [
                    {
                        "id": item.get("id"),
                        "name": item.get("name") or item.get("path") or "notebook",
                        "kernel_id": (item.get("kernel") or {}).get("id"),
                        "state": (item.get("kernel") or {}).get("execution_state", "unknown"),
                        "connections": (item.get("kernel") or {}).get("connections", 0),
                        "last_activity": (item.get("kernel") or {}).get("last_activity"),
                    }
                    for item in sess_list
                ]
                for nb in base["notebooks"]:
                    nb_key = f"{ep}:{nb.get('id') or nb.get('name')}"
                    prev_st = self._prev_nb_states.get(nb_key)
                    if prev_st == "busy" and nb["state"] == "idle":
                        self._record_event("done", f"Notebook '{nb['name']}' on {base['accelerator']} finished running (idle).")
                    self._prev_nb_states[nb_key] = nb["state"]
            except Exception as exc:
                base["warnings"].append(f"sessions: {exc}")

            if fut_stat is not None:
                try:
                    status_obj = fut_stat.result()
                    self._last_status_cache[ep] = (now_ts, status_obj)
                    base["runtime_status"] = status_obj
                except Exception as exc:
                    base["warnings"].append(f"status: {exc}")
                    if cached_status:
                        base["runtime_status"] = cached_status[1]
            elif cached_status:
                base["runtime_status"] = cached_status[1]

        all_kernels_idle = sessions_ok and all(nb.get("state") != "busy" for nb in base["notebooks"])
        currently_idle = all_kernels_idle and (gpu_util_max < 5.0) and not base["stale"]
        if currently_idle:
            if ep not in self._idle_since:
                self._idle_since[ep] = now_ts
            base["is_idle"] = True
            base["idle_seconds"] = int(now_ts - self._idle_since[ep])
        else:
            self._idle_since.pop(ep, None)
            base["is_idle"] = False
            base["idle_seconds"] = 0

        return base

    def _run_watchdogs(self, sessions_out: list[dict[str, Any]], usage_payload: dict[str, Any]) -> list[str]:
        stopped_eps: list[str] = []
        with self._lock:
            idle_limit_min = int(self.config.get("auto_stop_idle_min") or 0)
            budget_cap = float(self.config.get("budget_cap_cu") or 0.0)
            budget_auto_stop = bool(self.config.get("budget_auto_stop"))

        if idle_limit_min > 0:
            limit_sec = idle_limit_min * 60
            for s in sessions_out:
                if s["is_idle"] and s["idle_seconds"] >= limit_sec:
                    ep = s["endpoint"]
                    try:
                        self._unassign_endpoint(ep)
                        stopped_eps.append(ep)
                        self._record_event(
                            "autostop",
                            f"Auto-Stop: stopped {s['accelerator']} ({ep}) after {idle_limit_min} min idle.",
                        )
                    except Exception as exc:
                        self._record_event("error", f"Auto-Stop error on {ep}: {exc}")

        if budget_cap > 0 and usage_payload["session_burned"] >= budget_cap and not self._budget_triggered:
            self._budget_triggered = True
            self._record_event(
                "budget",
                f"Budget Cap reached: {usage_payload['session_burned']:.2f} / {budget_cap:.2f} CU.",
            )
            if budget_auto_stop:
                for s in sessions_out:
                    ep = s["endpoint"]
                    if ep in stopped_eps:
                        continue
                    try:
                        self._unassign_endpoint(ep)
                        stopped_eps.append(ep)
                        self._record_event(
                            "autostop",
                            f"Budget Auto-Stop: stopped {s['accelerator']} ({ep}) after exceeding {budget_cap:.2f} CU.",
                        )
                    except Exception as exc:
                        self._record_event("error", f"Budget Auto-Stop error on {ep}: {exc}")

        return stopped_eps

    def _unassign_endpoint(self, endpoint: str) -> None:
        with self._client_lock:
            local_sessions = state.store.list()
            for name, sess in list(local_sessions.items()):
                if sess.endpoint == endpoint:
                    state.store.remove(name)
                    state.history.log_event(name, "session_terminated", {"reason": "monitor_ui"})
            state.client.unassign(endpoint)
        self._idle_since.pop(endpoint, None)

    def refresh_once(self, force_assignments: bool = False) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        now_ts = time.time()
        try:
            with self._client_lock:
                usage_info = state.client.get_consumption_user_info()
                need_assign = (
                    force_assignments
                    or not self._assignments_list
                    or int(usage_info.assignments_count) != len(self._assignments_list)
                    or (now_ts - self._assignments_fetched_at) >= 20.0
                )
                if need_assign:
                    assignments = state.client.list_assignments()
                    self._assignments_list = assignments
                    self._assignments_fetched_at = now_ts
                else:
                    assignments = self._assignments_list
                local_sessions = state.store.list()

            self._assignments_cache = {a.endpoint: a for a in assignments}
            local_names = {s.endpoint: s.name for s in local_sessions.values()}
            balance = round(float(usage_info.paid_compute_units_balance), 2)
            rate = round(float(usage_info.consumption_rate_hourly), 2)

            if self.cu_baseline is None:
                self.cu_baseline = balance

            self._update_daily_usage(balance, rate, [a.accelerator.value for a in assignments])

            est_hours = round(balance / rate, 2) if rate > 0 else None
            usage_payload = {
                "balance": balance,
                "rate_per_hour": rate,
                "active_assignments": int(usage_info.assignments_count),
                "est_hours_remaining": est_hours,
                "session_burned": round(max(0.0, self.cu_baseline - balance), 2),
            }
            self._cu_history.append({
                "ts": now_iso,
                "balance": balance,
                "rate": rate,
            })

            sessions_out = [
                self._collect_session_detail(a, local_names, now_iso)
                for a in assignments
            ]

            active_eps = {a.endpoint for a in assignments}
            for ep in list(self._history.keys()):
                if ep not in active_eps:
                    del self._history[ep]
                    self._last_session_metrics.pop(ep, None)
                    self._idle_since.pop(ep, None)

            stopped_eps = self._run_watchdogs(sessions_out, usage_payload)
            if stopped_eps:
                sessions_out = [s for s in sessions_out if s["endpoint"] not in stopped_eps]
                usage_payload["active_assignments"] = len(sessions_out)

            self._history_save_counter += 1
            if self._history_save_counter >= 5:
                self._history_save_counter = 0
                self._save_metrics_history()

            days_dict = self.usage_log.get("days", {})
            daily_list = [days_dict[k] for k in sorted(days_dict.keys(), reverse=True)[:14]]

            with self._lock:
                cfg_copy = dict(self.config)
                events_copy = list(self._events)

            snapshot = {
                "ok": True,
                "timestamp": now_iso,
                "monitor_started_at": datetime.fromtimestamp(self.started_at, tz=timezone.utc).isoformat(),
                "config": cfg_copy,
                "interval_sec": cfg_copy["interval_sec"],
                "paused": cfg_copy["paused"],
                "usage": usage_payload,
                "sessions": sessions_out,
                "history": {ep: list(dq) for ep, dq in self._history.items()},
                "cu_history": list(self._cu_history),
                "daily_history": daily_list,
                "events": events_copy,
                "error": None,
            }
        except Exception as exc:
            logger.warning("Telemetry poll failed: %s", exc)
            with self._lock:
                prev = dict(self._latest)
                cfg_copy = dict(self.config)
                events_copy = list(self._events)
            prev["ok"] = False
            prev["timestamp"] = now_iso
            prev["config"] = cfg_copy
            prev["interval_sec"] = cfg_copy["interval_sec"]
            prev["paused"] = cfg_copy["paused"]
            prev["events"] = events_copy
            prev["error"] = str(exc)
            snapshot = prev

        with self._lock:
            self._latest = snapshot
        self._ready_event.set()
        return snapshot

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._latest

    def get_compact_snapshot(self, max_points: int = 80) -> dict[str, Any]:
        snap = dict(self.get_snapshot())
        hist = snap.get("history") or {}
        snap["history"] = {ep: pts[-max_points:] for ep, pts in hist.items()}
        snap["cu_history"] = (snap.get("cu_history") or [])[-max_points:]
        snap["events"] = (snap.get("events") or [])[:20]
        return snap

    def resolve_endpoint(self, endpoint: str | None = None) -> str:
        ep = (endpoint or "").strip()
        if ep:
            return ep
        snap = self.get_snapshot()
        sessions = snap.get("sessions") or []
        if len(sessions) == 1:
            return str(sessions[0]["endpoint"])
        if not sessions:
            raise FileNotFoundError("No active Colab session found.")
        eps = ", ".join(str(s["endpoint"]) for s in sessions)
        raise ValueError(f"Multiple active sessions ({eps}); please specify endpoint.")

    def stop_endpoint(self, endpoint: str) -> dict[str, Any]:
        self._unassign_endpoint(endpoint)
        self._record_event("stop", f"Manually stopped session {endpoint}.")
        return self.refresh_once(force_assignments=True)

    def create_session(
        self,
        session_name: str | None = None,
        gpu: str | None = None,
        tpu: str | None = None,
        high_mem: bool = False,
    ) -> dict[str, Any]:
        name = (session_name or "").strip() or uuid.uuid4().hex[:6]
        variant, accelerator, shape = resolve_runtime_options(
            gpu=gpu or None, tpu=tpu or None, high_mem=high_mem
        )

        old_timeout = os.environ.get("COLAB_CLI_REQUEST_TIMEOUT")
        old_retries = os.environ.get("COLAB_CLI_ASSIGN_RETRIES")
        os.environ["COLAB_CLI_REQUEST_TIMEOUT"] = "45"
        os.environ["COLAB_CLI_ASSIGN_RETRIES"] = "0"
        try:
            with self._client_lock:
                res = state.client.assign(
                    uuid.uuid4(), variant=variant, accelerator=accelerator, shape=shape
                )
        except TooManyAssignmentsError as exc:
            raise RuntimeError("Too many concurrent Colab sessions or temporary capacity limit reached.") from exc
        except ColabRequestError as exc:
            code = get_status_code(exc)
            if code == 503:
                raise RuntimeError(f"Colab servers are temporarily out of {accelerator.value} capacity (503 Service Unavailable).") from exc
            if code == 400 and accelerator != Accelerator.NONE:
                raise RuntimeError(f"Account lacks permission or quota for {accelerator.value}.") from exc
            raise RuntimeError(str(exc)) from exc
        finally:
            if old_timeout is None:
                os.environ.pop("COLAB_CLI_REQUEST_TIMEOUT", None)
            else:
                os.environ["COLAB_CLI_REQUEST_TIMEOUT"] = old_timeout
            if old_retries is None:
                os.environ.pop("COLAB_CLI_ASSIGN_RETRIES", None)
            else:
                os.environ["COLAB_CLI_ASSIGN_RETRIES"] = old_retries

        proxy_info = res.runtime_proxy_info
        s = SessionState(
            name=name,
            token=proxy_info.token,
            url=proxy_info.url,
            endpoint=res.endpoint,
            token_expires_at=proxy_info.expires_at(),
            variant=variant.value,
            accelerator=accelerator.value,
            machine_shape=Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name,
        )
        with self._client_lock:
            state.store.add(s)
            state.history.log_event(
                name,
                "session_created",
                {
                    "endpoint": res.endpoint,
                    "variant": variant.value,
                    "accelerator": accelerator.value,
                    "machine_shape": s.machine_shape,
                },
            )
        self._record_event("start", f"Started new session '{name}' ({accelerator.value} / {s.machine_shape}).")
        return self.refresh_once(force_assignments=True)

    def _get_assignment(self, endpoint: str) -> Any:
        a = self._assignments_cache.get(endpoint)
        if a is not None:
            return a
        with self._client_lock:
            assignments = state.client.list_assignments()
        self._assignments_cache = {x.endpoint: x for x in assignments}
        a = self._assignments_cache.get(endpoint)
        if a is None:
            raise FileNotFoundError(f"Active session not found: {endpoint}")
        return a

    def restart_kernels(self, endpoint: str, kernel_id: str | None = None) -> dict[str, Any]:
        a = self._get_assignment(endpoint)
        url = a.runtime_proxy_info.url
        tok = a.runtime_proxy_info.token

        target_ids: list[str] = []
        if kernel_id:
            target_ids = [kernel_id]
        else:
            sess_list = self._fetch_proxy_json(url, tok, "/api/sessions", timeout=10.0) or []
            for item in sess_list:
                kid = (item.get("kernel") or {}).get("id")
                if kid and kid not in target_ids:
                    target_ids.append(kid)

        if not target_ids:
            raise RuntimeError("No running kernel found on this session.")

        for kid in target_ids:
            self._proxy_request(url, tok, f"/api/kernels/{kid}/restart", method="POST", timeout=15.0)

        self._record_event("restart", f"Restarted {len(target_ids)} kernel(s) on {endpoint}.")
        return self.refresh_once()

    def list_files(self, endpoint: str, path: str = "content") -> dict[str, Any]:
        a = self._get_assignment(endpoint)
        clean_path = path.strip("/")
        quoted = quote(clean_path, safe="/")
        api_path = f"/api/contents/{quoted}" if quoted else "/api/contents"
        data = self._fetch_proxy_json(a.runtime_proxy_info.url, a.runtime_proxy_info.token, api_path, timeout=15.0)
        items = []
        for entry in data.get("content") or []:
            items.append({
                "name": entry.get("name"),
                "path": entry.get("path"),
                "type": entry.get("type"),
                "size": entry.get("size"),
                "last_modified": entry.get("last_modified"),
            })
        items.sort(key=lambda x: (0 if x["type"] == "directory" else 1, (x["name"] or "").lower()))
        return {"path": clean_path, "items": items}

    @staticmethod
    def _decode_contents_bytes(data: dict[str, Any], fallback_path: str) -> tuple[str, str, bytes]:
        content = data.get("content", "")
        fmt = data.get("format")
        if fmt == "base64":
            raw = base64.b64decode(content)
        elif fmt == "json":
            raw = json.dumps(content, indent=2, ensure_ascii=False).encode("utf-8")
        else:
            raw = str(content).encode("utf-8")
        filename = data.get("name") or Path(fallback_path).name or "download.bin"
        mime, _ = mimetypes.guess_type(filename)
        return filename, mime or "application/octet-stream", raw

    def fetch_file_bytes(self, endpoint: str, path: str, max_bytes: int) -> tuple[str, str, bytes]:
        a = self._get_assignment(endpoint)
        clean_path = path.strip("/")
        quoted = quote(clean_path, safe="/")
        meta = self._fetch_proxy_json(
            a.runtime_proxy_info.url,
            a.runtime_proxy_info.token,
            f"/api/contents/{quoted}",
            params={"content": "0"},
            timeout=15.0,
        )
        if meta.get("type") == "directory":
            raise IsADirectoryError("Cannot download a directory directly.")
        size = meta.get("size") or 0
        if size > max_bytes:
            raise ValueError(
                f"File is too large ({size / (1024 * 1024):.1f} MB). Use `colab download` for large files."
            )

        data = self._fetch_proxy_json(
            a.runtime_proxy_info.url,
            a.runtime_proxy_info.token,
            f"/api/contents/{quoted}",
            params={"content": "1"},
            timeout=60.0,
        )
        return self._decode_contents_bytes(data, clean_path)

    def preview_file(self, endpoint: str, path: str) -> dict[str, Any]:
        name, _, raw = self.fetch_file_bytes(endpoint, path, MAX_PREVIEW_BYTES)
        text = raw.decode("utf-8", errors="replace")
        return {"name": name, "path": path, "text": text}

    def tail_file(self, endpoint: str, path: str, lines: int = 120) -> dict[str, Any]:
        a = self._get_assignment(endpoint)
        clean_path = path.strip("/")
        quoted = quote(clean_path, safe="/")
        meta = self._fetch_proxy_json(
            a.runtime_proxy_info.url,
            a.runtime_proxy_info.token,
            f"/api/contents/{quoted}",
            params={"content": "0"},
            timeout=12.0,
        )
        if meta.get("type") == "directory":
            raise IsADirectoryError("Cannot tail a directory.")
        size = int(meta.get("size") or 0)
        if size > MAX_TAIL_BYTES:
            raise ValueError(
                f"Log file is too large ({size / (1024 * 1024):.1f} MB > 4 MB) to tail via Contents API."
            )
        data = self._fetch_proxy_json(
            a.runtime_proxy_info.url,
            a.runtime_proxy_info.token,
            f"/api/contents/{quoted}",
            params={"content": "1"},
            timeout=25.0,
        )
        name, _, raw = self._decode_contents_bytes(data, clean_path)
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        all_lines = text.splitlines()
        n = max(10, min(500, int(lines)))
        tail_lines = all_lines[-n:]
        return {
            "name": name,
            "path": clean_path,
            "size": size,
            "last_modified": meta.get("last_modified"),
            "total_lines": len(all_lines),
            "text": "\n".join(tail_lines),
        }

    def upload_file(self, endpoint: str, dir_path: str, filename: str, content_b64: str) -> dict[str, Any]:
        a = self._get_assignment(endpoint)
        safe_name = os.path.basename((filename or "").strip())
        if not safe_name or safe_name in (".", ".."):
            raise ValueError("Invalid filename.")
        raw_check = base64.b64decode(content_b64, validate=True)
        if len(raw_check) > MAX_UPLOAD_BYTES:
            raise ValueError(f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit.")

        clean_dir = (dir_path or "content").strip("/")
        remote_path = f"{clean_dir}/{safe_name}" if clean_dir else safe_name
        quoted = quote(remote_path, safe="/")
        payload = {
            "name": safe_name,
            "path": remote_path,
            "type": "file",
            "format": "base64",
            "content": content_b64,
            "chunk": 1,
        }
        headers = {
            "X-Colab-Runtime-Proxy-Token": a.runtime_proxy_info.token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        resp = self._get_http_session().put(
            a.runtime_proxy_info.url.rstrip("/") + f"/api/contents/{quoted}",
            params={"authuser": "0", "colab-runtime-proxy-token": a.runtime_proxy_info.token},
            headers=headers,
            json=payload,
            timeout=60.0,
        )
        resp.raise_for_status()
        self._record_event("file", f"Uploaded '{safe_name}' ({len(raw_check) / 1024:.1f} KB) to /{clean_dir}.")
        return resp.json()

    def make_dir(self, endpoint: str, dir_path: str, folder_name: str) -> dict[str, Any]:
        a = self._get_assignment(endpoint)
        safe_name = os.path.basename((folder_name or "").strip())
        if not safe_name or safe_name in (".", ".."):
            raise ValueError("Invalid folder name.")
        clean_dir = (dir_path or "content").strip("/")
        remote_path = f"{clean_dir}/{safe_name}" if clean_dir else safe_name
        quoted = quote(remote_path, safe="/")
        headers = {
            "X-Colab-Runtime-Proxy-Token": a.runtime_proxy_info.token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        resp = self._get_http_session().put(
            a.runtime_proxy_info.url.rstrip("/") + f"/api/contents/{quoted}",
            params={"authuser": "0", "colab-runtime-proxy-token": a.runtime_proxy_info.token},
            headers=headers,
            json={"type": "directory"},
            timeout=15.0,
        )
        resp.raise_for_status()
        self._record_event("file", f"Created folder /{remote_path}.")
        return resp.json()

    def delete_path(self, endpoint: str, path: str) -> None:
        a = self._get_assignment(endpoint)
        clean_path = (path or "").strip("/")
        if clean_path in ("", "content", "content/drive", "content/drive/MyDrive"):
            raise ValueError("Deleting root or Google Drive directories is not allowed.")
        quoted = quote(clean_path, safe="/")
        self._proxy_request(
            a.runtime_proxy_info.url,
            a.runtime_proxy_info.token,
            f"/api/contents/{quoted}",
            method="DELETE",
            timeout=20.0,
        )
        self._record_event("file", f"Deleted /{clean_path} on {endpoint}.")

    def _find_ssh_keys(self) -> tuple[Path, str] | None:
        ssh_dir = Path.home() / ".ssh"
        for priv_name in ("id_ed25519", "id_ecdsa"):
            priv = ssh_dir / priv_name
            pub = ssh_dir / f"{priv_name}.pub"
            if priv.exists() and pub.exists():
                return priv, pub.read_text(encoding="utf-8").strip()
        return None

    def _run_python_via_ssh(self, assignment: Any, py_code: str) -> str:
        key_pair = self._find_ssh_keys()
        if not key_pair:
            raise RuntimeError("No SSH key found")
        priv_path, pubkey = key_pair

        parsed = urlparse(assignment.runtime_proxy_info.url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_url = (
            f"{scheme}://{parsed.netloc}/colab/ssh"
            f"?colab-runtime-proxy-token={assignment.runtime_proxy_info.token}"
            "&colab-client-agent=colab-cli&colab-client-agent=ssh-mode-cmd"
        )
        ws = websocket.WebSocket()
        ws.connect(
            ws_url,
            header=[f"X-Colab-Ssh-Pubkey: {pubkey}", "X-Colab-Client-Agent: colab-cli"],
            timeout=6,
        )

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(8.0)
        port = srv.getsockname()[1]

        def bridge() -> None:
            conn = None
            try:
                conn, _ = srv.accept()

                def sock_to_ws() -> None:
                    try:
                        while True:
                            chunk = conn.recv(8192)
                            if not chunk:
                                break
                            ws.send_binary(chunk)
                    except Exception:
                        pass
                    finally:
                        try:
                            ws.close()
                        except Exception:
                            pass

                threading.Thread(target=sock_to_ws, daemon=True).start()
                while True:
                    op, frame = ws.recv_data(control_frame=True)
                    if op == websocket.ABNF.OPCODE_CLOSE:
                        break
                    if op in (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT):
                        conn.sendall(frame.encode("utf-8") if isinstance(frame, str) else frame)
            except Exception:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                try:
                    srv.close()
                except Exception:
                    pass
                try:
                    ws.close()
                except Exception:
                    pass

        threading.Thread(target=bridge, daemon=True).start()
        b64_code = base64.b64encode(py_code.encode("utf-8")).decode("ascii")
        remote_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64_code}').decode())\""
        res = subprocess.run(
            [
                "ssh",
                "-p",
                str(port),
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                f"UserKnownHostsFile={os.devnull}",
                "-o",
                "LogLevel=ERROR",
                "-i",
                str(priv_path),
                "root@127.0.0.1",
                remote_cmd,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or f"ssh exited {res.returncode}")
        return res.stdout

    def _run_python_via_ephemeral_kernel(self, assignment: Any, py_code: str) -> str:
        rt = ColabRuntime(assignment.runtime_proxy_info.url, assignment.runtime_proxy_info.token)
        try:
            outputs = rt.execute_code(py_code, timeout=15.0)
            texts = []
            for out in outputs:
                if out.get("output_type") == "error":
                    raise RuntimeError(f"{out.get('ename')}: {out.get('evalue')}")
                if "text" in out:
                    texts.append(out["text"])
            return "".join(texts)
        finally:
            rt.stop(shutdown_kernel=True)

    def _run_remote_python_json(self, endpoint: str, py_code: str) -> tuple[str, Any]:
        a = self._get_assignment(endpoint)
        try:
            raw_out = self._run_python_via_ssh(a, py_code)
            method = "ssh"
        except Exception:
            raw_out = self._run_python_via_ephemeral_kernel(a, py_code)
            method = "kernel"
        return method, json.loads(raw_out.strip().splitlines()[-1])

    def list_processes(self, endpoint: str) -> dict[str, Any]:
        py_code = (
            "import json, subprocess\n"
            "gpu_map = {}\n"
            "try:\n"
            "    g = subprocess.check_output(['nvidia-smi', '--query-compute-apps=pid,used_memory', '--format=csv,noheader,nounits'], text=True, stderr=subprocess.DEVNULL)\n"
            "    for ln in g.strip().splitlines():\n"
            "        parts = [p.strip() for p in ln.split(',')]\n"
            "        if len(parts) >= 2 and parts[0].isdigit():\n"
            "            gpu_map[int(parts[0])] = gpu_map.get(int(parts[0]), 0) + (int(parts[1]) if parts[1].isdigit() else 0)\n"
            "except Exception:\n"
            "    pass\n"
            "p = subprocess.check_output(['ps', '-eo', 'pid,pcpu,pmem,rss,args', '--sort=-rss'], text=True)\n"
            "rows = []\n"
            "for ln in p.splitlines()[1:40]:\n"
            "    cols = ln.strip().split(None, 4)\n"
            "    if len(cols) < 5 or not cols[0].isdigit():\n"
            "        continue\n"
            "    pid = int(cols[0])\n"
            "    rows.append({'pid': pid, 'cpu_pct': float(cols[1]), 'mem_pct': float(cols[2]), 'rss_mb': round(int(cols[3])/1024, 1), 'vram_mb': gpu_map.get(pid, 0), 'cmd': cols[4][:220]})\n"
            "rows.sort(key=lambda r: (-r['vram_mb'], -r['rss_mb']))\n"
            "print(json.dumps(rows[:25]))\n"
        )
        method, rows = self._run_remote_python_json(endpoint, py_code)
        for r in rows:
            cmd = r.get("cmd") or ""
            r["protected"] = r["pid"] <= 10 or any(m in cmd for m in PROTECTED_PROCESS_MARKERS)
        return {"endpoint": endpoint, "method": method, "processes": rows}

    def kill_process(self, endpoint: str, pid: int, force: bool = False) -> dict[str, Any]:
        if pid <= 10:
            raise ValueError("Cannot kill system PID <= 10.")
        py_code = (
            f"import json, os, signal\n"
            f"pid = {int(pid)}\n"
            f"cmdline = open(f'/proc/{{pid}}/cmdline', 'rb').read().replace(b'\\x00', b' ').decode('utf-8', 'replace')\n"
            f"markers = {list(PROTECTED_PROCESS_MARKERS)!r}\n"
            f"if any(m in cmdline for m in markers):\n"
            f"    raise RuntimeError('Cannot kill core Colab process: ' + cmdline[:100])\n"
            f"sig = signal.SIGKILL if {bool(force)!r} else signal.SIGTERM\n"
            f"os.kill(pid, sig)\n"
            f"print(json.dumps({{'killed': pid, 'signal': sig.name, 'cmd': cmdline[:120]}}))\n"
        )
        method, res = self._run_remote_python_json(endpoint, py_code)
        self._record_event("kill", f"Sent {res['signal']} to PID {pid} on {endpoint} ({method}).")
        return res

    def format_summary_text(self) -> str:
        snap = self.get_snapshot()
        usage = snap.get("usage") or {}
        sessions = snap.get("sessions") or []
        lines = [
            f"Colab Balance: {usage.get('balance', '--')} CU | Burn Rate: {usage.get('rate_per_hour', '--')} CU/hr | Active Sessions: {len(sessions)}"
        ]
        for s in sessions:
            res = s.get("resources") or {}
            ram = res.get("ram") or {}
            gpu = (res.get("gpus") or [None])[0]
            disk = res.get("disk") or {}
            gpu_str = (
                f"{gpu['name']} {gpu['used_gib']}/{gpu['total_gib']} GiB ({gpu['pct']}%, util {gpu['gpu_util']}%)"
                if gpu
                else s.get("accelerator", "CPU")
            )
            lines.append(
                f"- {s.get('name')} ({s['endpoint']}): {gpu_str} | RAM {ram.get('used_gib', '--')}/{ram.get('total_gib', '--')} GiB ({ram.get('pct', '--')}%) | Disk {disk.get('used_gib', '--')}/{disk.get('total_gib', '--')} GiB ({disk.get('pct', '--')}%) | Ping {s.get('ping_ms', '--')} ms"
            )
        if snap.get("error"):
            lines.append(f"Warning/Error: {snap['error']}")
        return "\n".join(lines)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            with self._lock:
                is_paused = bool(self.config.get("paused"))
                wait_sec = float(self.config.get("interval_sec") or 3.0)
            if not is_paused or not self._ready_event.is_set():
                self.refresh_once()
            elapsed = time.monotonic() - t0
            sleep_for = 1.0 if is_paused else max(0.25, wait_sec - elapsed)
            self._wake_event.wait(timeout=sleep_for)
            self._wake_event.clear()
