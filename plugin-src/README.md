# Colab Resource Monitor (Antigravity Plugin)

Copyright (c) 2026 khai.le (khailhust) — Licensed under the [MIT License](LICENSE).

Antigravity MCP App plugin bundling real-time Google Colab telemetry, Auto-Stop & Budget guardrails, VM file explorer, live log tailing, and GPU/Linux process management into the Antigravity side pane and sidebar (`colab-monitor_monitor`).

## Entry Points & MCP Tools

- **UI Resource (`ui://colab-monitor/app.html`):** Open via the **`+`** menu in the Antigravity side pane, **Plugins** in the left sidebar, or calling `open_monitor({})`.
- **Model Tools (`colab-monitor_monitor`):** `open_monitor`, `get_colab_status`, `list_vm_files`, `tail_vm_log`, `scan_vm_processes`, `manage_guardrails`, `start_colab_session`, `stop_colab_session`.
