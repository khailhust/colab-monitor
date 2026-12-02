---
name: colab-monitor
description: >-
  Monitor and control active Google Colab runtimes directly inside Antigravity
  using the colab-monitor MCP server and interactive MCP App UI (System RAM,
  GPU VRAM, GPU Compute Util %, Disk, proxy ping, CU balance & runway, Auto-Stop
  guardrails, VM files, pinned log tail, and GPU/Linux process monitor). Use when
  the user asks to monitor Colab resources, open the Colab Monitor panel, check
  Colab CU balance/burn rate, browse VM files, tail remote logs, scan GPU
  processes, or manage Colab runtimes.
---

# Colab Resource Monitor

This plugin provides both an **interactive MCP App dashboard** (openable in the
side pane or full-page sidebar) and direct MCP tools on the
**`colab-monitor_monitor`** server.

## Tool Catalog (`colab-monitor_monitor`)

| Tool | Purpose |
| :--- | :--- |
| `open_monitor` | Open or update the interactive **Colab Monitor** panel (`aux_pane` / `global` / inline). Accepts `{}` safely with optional `refresh` and `endpoint`. |
| `get_colab_status` | Return current Compute Units balance, hourly burn rate, active sessions, RAM/VRAM/GPU Util/Disk, and idle status. |
| `list_vm_files` | List files and directories on the Colab VM (`/content`, Drive, etc.) via Jupyter Contents API. |
| `tail_vm_log` | Read the last `N` lines (10–500) of a remote log/text file (`<= 4 MB`). |
| `scan_vm_processes` | List top GPU (`nvidia-smi`) and Linux (`ps`) processes on the Colab VM (SSH with ephemeral kernel fallback). |
| `manage_guardrails` | Read or configure `auto_stop_idle_min`, `budget_cap_cu`, `budget_auto_stop`, `interval_sec`, or `reset_baseline`. |
| `start_colab_session` | Provision a new Colab runtime (L4, A100, T4, G4, H100, or CPU). |
| `stop_colab_session` | Terminate a running Colab VM by endpoint ID (only when the user explicitly requests stopping a runtime). |

## Workflow Guidelines

- When the user asks to view, open, or monitor their Colab dashboard visually,
  call `open_monitor` (`{}`). Calling it again with `refresh: true` pushes an
  updated snapshot into an already-open pane.
- When the user only asks a quick status question (remaining CUs, VRAM%, log
  tail, running processes), call `get_colab_status`, `tail_vm_log`, or
  `scan_vm_processes` directly—unless they also want the panel open.
- Never extrapolate or fabricate Colab telemetry: report exact figures returned by
  the tool.
- Never stop a running session or terminate VM processes unless explicitly
  requested by the user.
