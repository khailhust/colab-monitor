# Copyright (c) 2026 khai.le (khailhust)
# SPDX-License-Identifier: MIT
"""MCP server and Antigravity MCP App entrypoint for Google Colab Resource Monitor."""

from __future__ import annotations

import argparse
import base64
import logging
import os
from pathlib import Path
import sys
from typing import Any

import anyio
from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from collector import (
    ColabTelemetryCollector,
    MAX_APP_DOWNLOAD_BYTES,
)

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("colab-monitor-mcp")

APP_URI = "ui://colab-monitor/app.html"
PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Colab Monitor"},
            {"type": "global", "title": "Colab Monitor"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}

_collector: ColabTelemetryCollector | None = None


def _get_collector() -> ColabTelemetryCollector:
    if _collector is None:
        raise ToolError("Colab collector is not initialized.")
    return _collector


def _app_html_path() -> Path:
    override = os.environ.get("COLAB_MONITOR_APP_HTML")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / "ui" / "app.html"


mcp = MCPServer(
    name="Colab Monitor",
    instructions=(
        "Monitor and control active Google Colab runtimes (CPU/RAM, GPU VRAM/Compute Util, "
        "Disk, proxy ping latency, notebooks, VM files, log tails, GPU/Linux processes, "
        "CU balance/burn rate, and Auto-Stop/Budget guardrails)."
    ),
)


@mcp.resource(
    APP_URI,
    name="Colab Resource Monitor UI",
    title="Colab Resource Monitor",
    description="Interactive Google Colab telemetry dashboard UI.",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def colab_monitor_app_html() -> str:
    path = _app_html_path()
    if not path.exists():
        raise FileNotFoundError(f"MCP App HTML bundle missing: {path}")
    return path.read_text(encoding="utf-8")


@mcp.tool(
    name="open_monitor",
    title="Open Colab Monitor",
    description=(
        "Open the interactive Google Colab Resource Monitor panel (charts, GPU VRAM/Util, "
        "CU burn rate, guardrails, VM files, pinned live logs, and process monitor). "
        "All arguments are optional; pass {} to open the live dashboard."
    ),
    meta=PANE_META,
)
async def open_monitor(refresh: bool = False, endpoint: str | None = None) -> types.CallToolResult:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    if refresh:
        await anyio.to_thread.run_sync(col.refresh_once)
    snap = col.get_compact_snapshot(max_points=60)
    prefs = col.get_ui_prefs()
    summary = await anyio.to_thread.run_sync(col.format_summary_text)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=summary)],
        structuredContent={
            "snapshot": snap,
            "ui_prefs": prefs,
            "focus_endpoint": endpoint,
        },
    )


@mcp.tool(
    name="get_colab_status",
    title="Get Colab Status",
    description="Get current Google Colab Compute Units balance, burn rate, active VMs, RAM/VRAM/GPU Util/Disk, and idle status.",
)
async def get_colab_status(refresh: bool = False) -> dict[str, Any]:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    if refresh:
        await anyio.to_thread.run_sync(col.refresh_once)
    snap = col.get_compact_snapshot(max_points=10)
    return {
        "summary": col.format_summary_text(),
        "usage": snap.get("usage"),
        "config": snap.get("config"),
        "sessions": snap.get("sessions"),
        "daily_history": snap.get("daily_history"),
        "error": snap.get("error"),
    }


@mcp.tool(
    name="list_vm_files",
    title="List Colab VM Files",
    description="List files and directories on an active Colab VM via Jupyter Contents API.",
)
async def list_vm_files(path: str = "content", endpoint: str | None = None) -> dict[str, Any]:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    try:
        ep = await anyio.to_thread.run_sync(col.resolve_endpoint, endpoint)
        return await anyio.to_thread.run_sync(col.list_files, ep, path)
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="tail_vm_log",
    title="Tail Colab VM Log File",
    description="Read the last N lines (10-500) of a log or text file (<= 4 MB) on an active Colab VM.",
)
async def tail_vm_log(path: str, lines: int = 120, endpoint: str | None = None) -> dict[str, Any]:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    try:
        ep = await anyio.to_thread.run_sync(col.resolve_endpoint, endpoint)
        return await anyio.to_thread.run_sync(col.tail_file, ep, path, lines)
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="scan_vm_processes",
    title="Scan Colab VM Processes",
    description="List top GPU and CPU/RAM processes on a Colab VM using nvidia-smi and ps (via SSH or ephemeral kernel fallback).",
)
async def scan_vm_processes(endpoint: str | None = None) -> dict[str, Any]:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    try:
        ep = await anyio.to_thread.run_sync(col.resolve_endpoint, endpoint)
        return await anyio.to_thread.run_sync(col.list_processes, ep)
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="manage_guardrails",
    title="Configure Colab Guardrails",
    description="Inspect or update Auto-Stop Idle minutes, CU Budget Cap, Budget Auto-Stop, polling interval, or reset session CU baseline.",
)
async def manage_guardrails(
    auto_stop_idle_min: int | None = None,
    budget_cap_cu: float | None = None,
    budget_auto_stop: bool | None = None,
    interval_sec: float | None = None,
    reset_baseline: bool = False,
) -> dict[str, Any]:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    patch: dict[str, Any] = {}
    if auto_stop_idle_min is not None:
        patch["auto_stop_idle_min"] = auto_stop_idle_min
    if budget_cap_cu is not None:
        patch["budget_cap_cu"] = budget_cap_cu
    if budget_auto_stop is not None:
        patch["budget_auto_stop"] = budget_auto_stop
    if interval_sec is not None:
        patch["interval_sec"] = interval_sec
    if patch:
        await anyio.to_thread.run_sync(col.set_config, patch)
    if reset_baseline:
        await anyio.to_thread.run_sync(col.reset_budget_baseline)
    snap = col.get_compact_snapshot(max_points=5)
    return {"config": snap.get("config"), "usage": snap.get("usage")}


@mcp.tool(
    name="start_colab_session",
    title="Start Colab Session",
    description="Provision a new Google Colab runtime (gpu e.g. 'L4', 'T4', 'A100', 'G4', 'H100', or gpu=None for CPU).",
)
async def start_colab_session(
    gpu: str | None = "L4",
    tpu: str | None = None,
    session_name: str | None = None,
    high_mem: bool = False,
) -> dict[str, Any]:
    col = _get_collector()
    try:
        gpu_arg = None if (not gpu or gpu.upper() == "NONE") else gpu
        await anyio.to_thread.run_sync(col.create_session, session_name, gpu_arg, tpu, high_mem)
        snap = col.get_compact_snapshot(max_points=10)
        return {"summary": col.format_summary_text(), "sessions": snap.get("sessions")}
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="stop_colab_session",
    title="Stop Colab Session",
    description="Terminate an active Google Colab VM session by endpoint ID.",
)
async def stop_colab_session(endpoint: str) -> dict[str, Any]:
    col = _get_collector()
    try:
        await anyio.to_thread.run_sync(col.stop_endpoint, endpoint)
        snap = col.get_compact_snapshot(max_points=10)
        return {"summary": col.format_summary_text(), "sessions": snap.get("sessions")}
    except Exception as exc:
        raise ToolError(str(exc)) from exc


# --- App-only tools (called exclusively by ui://colab-monitor/app.html) ---


@mcp.tool(name="app_get_snapshot", meta=APP_ONLY_META)
async def app_get_snapshot(refresh: bool = False) -> types.CallToolResult:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.ensure_ready, 10.0)
    snap = (
        await anyio.to_thread.run_sync(col.refresh_once)
        if refresh
        else col.get_snapshot()
    )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        structuredContent={"snapshot": snap, "ui_prefs": col.get_ui_prefs()},
    )


@mcp.tool(name="app_update_config", meta=APP_ONLY_META)
async def app_update_config(patch: dict[str, Any]) -> types.CallToolResult:
    col = _get_collector()
    await anyio.to_thread.run_sync(col.set_config, patch)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        structuredContent={"snapshot": col.get_snapshot(), "ui_prefs": col.get_ui_prefs()},
    )


@mcp.tool(name="app_update_ui_prefs", meta=APP_ONLY_META)
async def app_update_ui_prefs(patch: dict[str, Any]) -> types.CallToolResult:
    col = _get_collector()
    prefs = await anyio.to_thread.run_sync(col.set_ui_prefs, patch)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        structuredContent={"ui_prefs": prefs},
    )


@mcp.tool(name="app_reset_budget", meta=APP_ONLY_META)
async def app_reset_budget() -> types.CallToolResult:
    col = _get_collector()
    snap = await anyio.to_thread.run_sync(col.reset_budget_baseline)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        structuredContent={"snapshot": snap, "ui_prefs": col.get_ui_prefs()},
    )


@mcp.tool(name="app_new_session", meta=APP_ONLY_META)
async def app_new_session(
    session_name: str | None = None,
    gpu: str | None = None,
    tpu: str | None = None,
    high_mem: bool = False,
) -> types.CallToolResult:
    col = _get_collector()
    try:
        snap = await anyio.to_thread.run_sync(col.create_session, session_name, gpu, tpu, high_mem)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent={"snapshot": snap},
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_stop_session", meta=APP_ONLY_META)
async def app_stop_session(endpoint: str) -> types.CallToolResult:
    col = _get_collector()
    try:
        snap = await anyio.to_thread.run_sync(col.stop_endpoint, endpoint)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent={"snapshot": snap},
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_restart_kernel", meta=APP_ONLY_META)
async def app_restart_kernel(endpoint: str, kernel_id: str | None = None) -> types.CallToolResult:
    col = _get_collector()
    try:
        snap = await anyio.to_thread.run_sync(col.restart_kernels, endpoint, kernel_id)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent={"snapshot": snap},
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_list_files", meta=APP_ONLY_META)
async def app_list_files(endpoint: str, path: str = "content") -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(col.list_files, endpoint, path)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent=data,
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_preview_file", meta=APP_ONLY_META)
async def app_preview_file(endpoint: str, path: str) -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(col.preview_file, endpoint, path)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent=data,
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_download_file", meta=APP_ONLY_META)
async def app_download_file(endpoint: str, path: str) -> types.CallToolResult:
    col = _get_collector()
    try:
        name, mime, raw = await anyio.to_thread.run_sync(
            col.fetch_file_bytes, endpoint, path, MAX_APP_DOWNLOAD_BYTES
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=name)],
            structuredContent={
                "name": name,
                "mime": mime,
                "size": len(raw),
                "content_b64": base64.b64encode(raw).decode("ascii"),
            },
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_tail_file", meta=APP_ONLY_META)
async def app_tail_file(endpoint: str, path: str, lines: int = 120) -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(col.tail_file, endpoint, path, lines)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent=data,
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_upload_file", meta=APP_ONLY_META)
async def app_upload_file(
    endpoint: str, dir_path: str, filename: str, content_b64: str
) -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(
            col.upload_file, endpoint, dir_path, filename, content_b64
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent={"ok": True, "item": data},
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_make_dir", meta=APP_ONLY_META)
async def app_make_dir(endpoint: str, dir_path: str, folder_name: str) -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(col.make_dir, endpoint, dir_path, folder_name)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent={"ok": True, "item": data},
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_delete_path", meta=APP_ONLY_META)
async def app_delete_path(endpoint: str, path: str) -> types.CallToolResult:
    col = _get_collector()
    try:
        await anyio.to_thread.run_sync(col.delete_path, endpoint, path)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent={"ok": True},
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_list_processes", meta=APP_ONLY_META)
async def app_list_processes(endpoint: str) -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(col.list_processes, endpoint)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent=data,
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(name="app_kill_process", meta=APP_ONLY_META)
async def app_kill_process(endpoint: str, pid: int, force: bool = False) -> types.CallToolResult:
    col = _get_collector()
    try:
        data = await anyio.to_thread.run_sync(col.kill_process, endpoint, pid, force)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structuredContent=data,
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


def main() -> None:
    global _collector
    parser = argparse.ArgumentParser(description="Google Colab Resource Monitor MCP Server")
    parser.add_argument("--data_dir", default=None)
    parser.add_argument("--interval", type=float, default=3.0)
    args, _ = parser.parse_known_args()

    data_dir = Path(args.data_dir) if args.data_dir else None
    _collector = ColabTelemetryCollector(default_interval=args.interval, data_dir=data_dir)
    _collector.start(block_initial=False)
    try:
        mcp.run(transport="stdio")
    finally:
        _collector.stop()


if __name__ == "__main__":
    main()
