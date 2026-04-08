from __future__ import annotations

import json
import os
import platform
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text("utf-8")
    except OSError:
        return None


def _parse_proc_meminfo() -> dict[str, int] | None:
    text = _read_text(Path("/proc/meminfo"))
    if text is None:
        return None
    parsed: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        parts = value.strip().split()
        if not parts:
            continue
        try:
            parsed[key] = int(parts[0]) * 1024
        except ValueError:
            continue
    return parsed


def _linux_memory_snapshot() -> dict[str, Any] | None:
    meminfo = _parse_proc_meminfo()
    if meminfo is None:
        return None
    total = meminfo.get("MemTotal")
    available = meminfo.get("MemAvailable")
    free = meminfo.get("MemFree")
    used = None
    if total is not None and available is not None:
        used = total - available
    return {
        "total_bytes": total,
        "available_bytes": available,
        "free_bytes": free,
        "used_bytes": used,
        "used_percent": round((used / total) * 100, 1) if total and used is not None else None,
    }


def _linux_uptime_seconds() -> float | None:
    text = _read_text(Path("/proc/uptime"))
    if text is None:
        return None
    try:
        return float(text.split()[0])
    except (IndexError, ValueError):
        return None


def _parse_cpu_times() -> tuple[int, int] | None:
    text = _read_text(Path("/proc/stat"))
    if text is None:
        return None
    for line in text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()[1:]
        try:
            values = [int(part) for part in parts]
        except ValueError:
            return None
        if not values:
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        return total, idle
    return None


def _thermal_snapshot() -> dict[str, Any] | None:
    thermal_zone = Path("/sys/class/thermal/thermal_zone0/temp")
    text = _read_text(thermal_zone)
    if text is None:
        return None
    try:
        raw_value = float(text.strip())
    except ValueError:
        return None
    celsius = raw_value / 1000.0 if raw_value > 1000 else raw_value
    return {
        "celsius": round(celsius, 1),
        "fahrenheit": round((celsius * 9 / 5) + 32, 1),
    }


def _disk_snapshot(path: Path) -> dict[str, Any]:
    usage = os.statvfs(path)
    total = usage.f_frsize * usage.f_blocks
    free = usage.f_frsize * usage.f_bavail
    used = total - free
    return {
        "path": str(path),
        "total_bytes": total,
        "free_bytes": free,
        "used_bytes": used,
        "used_percent": round((used / total) * 100, 1) if total else None,
    }


def _load_average() -> dict[str, Any] | None:
    try:
        one, five, fifteen = os.getloadavg()
    except OSError:
        return None
    return {"1m": round(one, 2), "5m": round(five, 2), "15m": round(fifteen, 2)}


def _top_processes(limit: int = 8) -> list[dict[str, Any]]:
    result = subprocess.run(
        ["ps", "-axo", "pid,comm,%cpu,%mem,etime,args", "--sort=-%cpu"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []

    lines = [line.rstrip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) <= 1:
        return []

    rows: list[dict[str, Any]] = []
    for line in lines[1 : limit + 1]:
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        pid, command, cpu, mem, elapsed, args = parts
        try:
            cpu_value = float(cpu)
        except ValueError:
            cpu_value = None
        try:
            mem_value = float(mem)
        except ValueError:
            mem_value = None
        rows.append(
            {
                "pid": int(pid),
                "command": command,
                "cpu_percent": cpu_value,
                "memory_percent": mem_value,
                "elapsed": elapsed,
                "args": args,
            }
        )
    return rows


@dataclass(slots=True)
class CpuUsageSampler:
    previous_total: int | None = None
    previous_idle: int | None = None

    def read_percent(self) -> float | None:
        current = _parse_cpu_times()
        if current is None:
            return None
        total, idle = current
        if self.previous_total is None or self.previous_idle is None:
            self.previous_total = total
            self.previous_idle = idle
            return None
        total_delta = total - self.previous_total
        idle_delta = idle - self.previous_idle
        self.previous_total = total
        self.previous_idle = idle
        if total_delta <= 0:
            return None
        return round((1 - (idle_delta / total_delta)) * 100, 1)


class DiagnosticsCollector:
    def __init__(self) -> None:
        self.started_at = time.time()
        self._cpu_sampler = CpuUsageSampler()

    def snapshot(self, app_state: Any) -> dict[str, Any]:
        now = time.time()
        library_payload = app_state.library.tree_payload()
        root_children = library_payload["root"].get("children") or []
        session_values = list(app_state.sessions._sessions.values())
        asset_values = list(app_state.vod_assets._assets.values())
        connected_service = app_state.control.connected_service if app_state.control is not None else None

        return {
            "generated_at": now,
            "worker": {
                "pid": os.getpid(),
                "hostname": platform.node(),
                "platform": platform.platform(),
                "python": platform.python_version(),
                "started_at": self.started_at,
                "uptime_seconds": now - self.started_at,
                "watch_task": self._task_snapshot(app_state.watch_task),
                "downloads_dir": str(app_state.settings.downloads_dir),
                "runtime_dir": str(app_state.settings.runtime_dir),
                "startup_cleanup_enabled": app_state.settings.startup_cleanup_enabled,
                "hls_session_ttl_seconds": app_state.settings.hls_session_ttl_seconds,
                "vod_asset_ttl_seconds": app_state.settings.vod_asset_ttl_seconds,
                "vod_asset_max_bytes": app_state.settings.vod_asset_max_bytes,
                "library_signature": library_payload["signature"],
                "library_generated_at": library_payload["generated_at"],
                "library_root_entries": len(root_children),
            },
            "system": {
                "uptime_seconds": _linux_uptime_seconds(),
                "cpu_percent": self._cpu_sampler.read_percent(),
                "load_average": _load_average(),
                "memory": _linux_memory_snapshot(),
                "disk": _disk_snapshot(app_state.settings.downloads_dir),
                "thermal": _thermal_snapshot(),
            },
            "processes": {
                "top": _top_processes(),
            },
            "control": {
                "enabled": app_state.control is not None,
                "connected": connected_service is not None,
                "service_type": app_state.settings.service_type,
                "connected_service": None
                if connected_service is None
                else {
                    "name": connected_service.name,
                    "host": connected_service.host,
                    "port": connected_service.port,
                },
            },
            "advertiser": {
                "enabled": app_state.advertiser is not None,
                "service_type": app_state.settings.advertised_service_type,
                "service_name": app_state.settings.advertised_service_name,
                "host": app_state.settings.advertised_service_host,
                "port": app_state.settings.port,
            },
            "filesystem": {
                "root_path": str(app_state.settings.downloads_dir),
                "generated_at": library_payload["generated_at"],
                "signature": library_payload["signature"],
                "tree": library_payload["root"],
            },
            "sessions": {
                "count": len(session_values),
                "storage": app_state.sessions.storage_stats(),
                "items": [
                    {
                        "session_id": session.session_id,
                        "item_id": session.item.item_id,
                        "title": session.item.display_name,
                        "relative_path": session.item.relative_path,
                        "ready": session.ready,
                        "buffered_segment_count": session.buffered_segment_count,
                        "encoder": session.encoder,
                        "error": session.error,
                        "created_at": session.created_at,
                        "last_access_at": session.last_access_at,
                        "state": self._session_state(session, now),
                        "age_seconds": max(0.0, now - session.created_at),
                        "last_access_age_seconds": max(0.0, now - session.last_access_at),
                        "task": self._task_snapshot(session.task),
                    }
                    for session in sorted(session_values, key=lambda value: value.created_at, reverse=True)
                ],
            },
            "vod_assets": {
                "count": len(asset_values),
                "storage": app_state.vod_assets.storage_stats(),
                "items": [
                    {
                        "asset_id": asset.asset_id,
                        "item_id": asset.item.item_id,
                        "title": asset.item.display_name,
                        "relative_path": asset.item.relative_path,
                        "ready": asset.ready,
                        "cached_on_pi": asset.cached_on_pi,
                        "bytes_ready": asset.bytes_ready,
                        "content_length": asset.content_length,
                        "encoder": asset.encoder,
                        "error": asset.error,
                        "created_at": asset.created_at,
                        "last_access_at": asset.last_access_at,
                        "state": self._asset_state(asset, now),
                        "age_seconds": max(0.0, now - asset.created_at),
                        "last_access_age_seconds": max(0.0, now - asset.last_access_at),
                        "task": self._task_snapshot(asset.task),
                    }
                    for asset in sorted(asset_values, key=lambda value: value.created_at, reverse=True)
                ],
            },
        }

    @staticmethod
    def _task_snapshot(task: Any) -> dict[str, Any] | None:
        if task is None:
            return None
        return {
            "done": bool(task.done()),
            "cancelled": bool(task.cancelled()),
            "name": task.get_name() if hasattr(task, "get_name") else None,
        }

    @staticmethod
    def _session_state(session: Any, now: float) -> str:
        if session.error:
            return "error"
        if session.task is not None and not session.task.done():
            return "preparing"
        if session.ready and (now - session.last_access_at) <= 8:
            return "serving"
        if session.ready:
            return "ready"
        return "idle"

    @staticmethod
    def _asset_state(asset: Any, now: float) -> str:
        if asset.error:
            return "error"
        if asset.task is not None and not asset.task.done():
            return "building"
        if asset.ready and (now - asset.last_access_at) <= 8:
            return "streaming"
        if asset.ready:
            return "ready"
        return "idle"


def render_dashboard(payload: dict[str, Any]) -> str:
    initial_json = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Kinopub Pi Diagnostics</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #111111;
      --panel: #181818;
      --panel-2: #1f1f1f;
      --border: #2a2d2e;
      --text: #cccccc;
      --muted: #8b8b8b;
      --accent: #4fc1ff;
      --warn: #d7ba7d;
      --bad: #f48771;
      --good: #89d185;
      --hover: #2a2d2e;
      --selection: #37373d;
      font-family: ui-monospace, "SF Mono", Menlo, Monaco, Consolas, monospace;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }}
    main {{
      max-width: 1440px;
      margin: 0 auto;
      padding: 16px;
    }}
    h1, h2, h3, p {{ margin: 0; }}
    h1 {{ font-size: 21px; margin-bottom: 4px; }}
    h2 {{ font-size: 12px; margin-bottom: 10px; color: var(--accent); text-transform: uppercase; letter-spacing: 0.08em; }}
    .subtle {{ color: var(--muted); font-size: 12px; }}
    .layout {{
      display: grid;
      grid-template-columns: minmax(280px, 340px) minmax(0, 1fr);
      gap: 14px;
      align-items: start;
      margin-top: 12px;
    }}
    .sticky {{
      position: sticky;
      top: 12px;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 10px;
      margin-bottom: 10px;
    }}
    .panel {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      overflow: hidden;
      box-shadow: inset 0 1px 0 rgba(255,255,255,0.02);
    }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
      gap: 8px;
    }}
    .stat {{
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 8px;
      background: var(--panel-2);
    }}
    .label {{ color: var(--muted); font-size: 11px; margin-bottom: 4px; text-transform: uppercase; letter-spacing: 0.06em; }}
    .value {{ font-size: 17px; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }}
    th, td {{
      padding: 8px 6px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
    }}
    th {{ color: var(--muted); font-weight: 600; }}
    code {{
      color: var(--text);
      word-break: break-word;
    }}
    .pill {{
      display: inline-block;
      padding: 1px 6px;
      border-radius: 999px;
      font-size: 10px;
      border: 1px solid var(--border);
      color: var(--muted);
    }}
    .ok {{ color: var(--good); }}
    .warn {{ color: var(--warn); }}
    .bad {{ color: var(--bad); }}
    .danger {{
      color: var(--bad);
      border-color: rgba(255, 107, 107, 0.35);
    }}
    pre {{
      margin: 0;
      white-space: pre-wrap;
      word-break: break-word;
      font-size: 12px;
    }}
    a {{ color: var(--accent); }}
    button {{
      appearance: none;
      border: 1px solid var(--border);
      background: transparent;
      color: var(--text);
      border-radius: 4px;
      padding: 4px 8px;
      font: inherit;
      cursor: pointer;
    }}
    button:hover:enabled {{
      background: var(--hover);
    }}
    button:disabled {{
      opacity: 0.5;
      cursor: wait;
    }}
    .fs-panel {{
      padding: 0;
      overflow: hidden;
    }}
    .fs-header {{
      padding: 12px 12px 10px;
      border-bottom: 1px solid var(--border);
    }}
    .fs-header h2 {{
      margin-bottom: 8px;
    }}
    .fs-summary {{
      display: grid;
      gap: 2px;
      font-size: 11px;
      line-height: 1.4;
    }}
    .filesystem-tree {{
      padding: 6px 0 10px;
      display: block;
    }}
    .fs-node {{
      border: 0;
      border-radius: 0;
      padding: 0;
      background: transparent;
    }}
    .fs-row {{
      display: flex;
      gap: 8px;
      align-items: center;
      justify-content: space-between;
      min-height: 24px;
      padding: 1px 8px 1px 10px;
    }}
    .fs-row:hover {{
      background: var(--hover);
    }}
    .fs-main {{
      min-width: 0;
      flex: 1;
    }}
    .fs-title-row {{
      display: flex;
      gap: 6px;
      align-items: center;
      min-width: 0;
    }}
    .fs-name {{
      font-size: 12px;
      word-break: break-word;
      line-height: 1.25;
    }}
    .fs-meta {{
      color: var(--muted);
      font-size: 10px;
      margin-top: 1px;
      word-break: break-word;
    }}
    .toggle {{
      min-width: 16px;
      width: 16px;
      height: 16px;
      padding: 0;
      text-align: center;
      border: 0;
      background: transparent;
      color: var(--muted);
      border-radius: 2px;
      line-height: 1;
      font-size: 11px;
    }}
    .ghost {{
      visibility: hidden;
    }}
    .fs-children {{
      margin-left: 16px;
      display: block;
      border-left: 1px solid rgba(255,255,255,0.05);
    }}
    .fs-actions {{
      display: flex;
      gap: 6px;
      margin-left: 8px;
      flex-shrink: 0;
      opacity: 0;
    }}
    .fs-row:hover .fs-actions,
    .fs-row:focus-within .fs-actions {{
      opacity: 1;
    }}
    .fs-delete {{
      color: var(--bad);
      padding: 2px 7px;
      font-size: 11px;
    }}
    .error-box {{
      color: var(--bad);
      font-size: 12px;
      margin: 8px 12px 0;
      white-space: pre-wrap;
    }}
    @media (max-width: 960px) {{
      .layout {{
        grid-template-columns: 1fr;
      }}
      .sticky {{
        position: static;
      }}
    }}
  </style>
</head>
<body>
  <main>
    <h1>Kinopub Pi Diagnostics</h1>
    <p class="subtle">Auto-refresh every 1.5s. JSON endpoint: <a href="/diagnostics.json">/diagnostics.json</a></p>
    <div id="app"></div>
  </main>
  <script id="initial-data" type="application/json">{initial_json}</script>
  <script>
    let currentPayload = JSON.parse(document.getElementById("initial-data").textContent);
    const expandedNodes = new Set(["folder:root"]);
    const deletingItems = new Set();
    let filesystemError = "";

    function esc(value) {{
      return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
    }}

    function fmtBytes(value) {{
      if (value == null) return "n/a";
      let size = Number(value);
      const units = ["B", "KB", "MB", "GB", "TB"];
      let idx = 0;
      while (size >= 1024 && idx < units.length - 1) {{
        size /= 1024;
        idx += 1;
      }}
      return idx === 0 ? `${{Math.round(size)}} ${{units[idx]}}` : `${{size.toFixed(1)}} ${{units[idx]}}`;
    }}

    function fmtTime(value) {{
      if (value == null) return "n/a";
      return new Date(value * 1000).toLocaleString();
    }}

    function fmtAgo(seconds) {{
      if (seconds == null) return "n/a";
      const total = Math.max(0, Math.floor(seconds));
      const h = Math.floor(total / 3600);
      const m = Math.floor((total % 3600) / 60);
      const s = total % 60;
      return `${{String(h).padStart(2, "0")}}h ${{String(m).padStart(2, "0")}}m ${{String(s).padStart(2, "0")}}s`;
    }}

    function taskText(task) {{
      if (!task) return "none";
      if (task.cancelled) return "cancelled";
      if (task.done) return "done";
      return task.name ? `running (${{task.name}})` : "running";
    }}

    function stateTone(state) {{
      if (state === "error") return "bad";
      if (state === "serving" || state === "streaming" || state === "ready") return "ok";
      return "warn";
    }}

    function row(cells) {{
      return `<tr>${{cells.map((cell) => `<td>${{cell}}</td>`).join("")}}</tr>`;
    }}

    function clonePayload(payload) {{
      return JSON.parse(JSON.stringify(payload));
    }}

    function removeNodeById(node, targetId) {{
      if (!node || !Array.isArray(node.children)) return false;
      const nextChildren = [];
      let removed = false;
      for (const child of node.children) {{
        if (child.item_id === targetId) {{
          removed = true;
          continue;
        }}
        if (removeNodeById(child, targetId)) {{
          removed = true;
        }}
        nextChildren.push(child);
      }}
      if (removed) {{
        node.children = nextChildren;
        node.media_count = nextChildren.reduce((sum, child) => sum + Number(child.media_count || 0), 0);
        node.size_bytes = nextChildren.reduce((sum, child) => sum + Number(child.size_bytes || 0), 0);
      }}
      return removed;
    }}

    function updateTreeSummaries(node) {{
      if (!node || !Array.isArray(node.children)) return;
      for (const child of node.children) {{
        updateTreeSummaries(child);
      }}
      node.media_count = node.children.reduce((sum, child) => sum + Number(child.media_count || 0), 0);
      node.size_bytes = node.children.reduce((sum, child) => sum + Number(child.size_bytes || 0), 0);
    }}

    function toggleNode(itemId) {{
      if (expandedNodes.has(itemId)) expandedNodes.delete(itemId);
      else expandedNodes.add(itemId);
      render(currentPayload);
    }}

    async function deleteItem(itemId, label) {{
      const confirmed = window.confirm(`Delete "${{label}}" permanently from the downloads folder?`);
      if (!confirmed) return;

      const previousPayload = clonePayload(currentPayload);
      deletingItems.add(itemId);
      filesystemError = "";
      removeNodeById(currentPayload.filesystem?.tree, itemId);
      updateTreeSummaries(currentPayload.filesystem?.tree);
      render(currentPayload);

      try {{
        const response = await fetch(`/library/items/${{encodeURIComponent(itemId)}}`, {{
          method: "DELETE",
          headers: {{ "Accept": "application/json" }},
        }});
        if (!response.ok) {{
          const text = await response.text();
          throw new Error(text || `HTTP ${{response.status}}`);
        }}
        await refresh();
      }} catch (error) {{
        currentPayload = previousPayload;
        filesystemError = String(error);
        render(currentPayload);
      }} finally {{
        deletingItems.delete(itemId);
      }}
    }}

    function renderFilesystemNode(node, depth = 0) {{
      const hasChildren = Array.isArray(node.children) && node.children.length > 0;
      const isExpanded = expandedNodes.has(node.item_id) || (depth < 1 && hasChildren);
      if (isExpanded && hasChildren) expandedNodes.add(node.item_id);
      const isDeleting = deletingItems.has(node.item_id);
      const icon = node.type === "folder" ? "▸" : "•";
      const title = node.type === "folder" ? node.display_name : `${{node.display_name}}.mkv`;
      const metaBits = [fmtBytes(node.size_bytes)];
      if (node.type === "folder") metaBits.push(`${{node.media_count || 0}} media`);
      else metaBits.push(node.relative_path || ".");
      const toggle = hasChildren
        ? `<button class="toggle" type="button" data-toggle="${{esc(node.item_id)}}" aria-label="Toggle">${{isExpanded ? "▾" : "▸"}}</button>`
        : `<button class="toggle ghost" type="button" tabindex="-1">${{icon}}</button>`;
      const deleteButton = node.item_id === "folder:root"
        ? ""
        : `<button class="fs-delete" type="button" data-delete="${{esc(node.item_id)}}" data-label="${{esc(title)}}" ${{isDeleting ? "disabled" : ""}}>${{isDeleting ? "..." : "Delete"}}</button>`;
      return `
        <div class="fs-node">
          <div class="fs-row">
            <div class="fs-main">
              <div class="fs-title-row">
                ${{toggle}}
                <div class="fs-name">${{esc(title)}}</div>
              </div>
              <div class="fs-meta">${{esc(metaBits.join(" • "))}}</div>
            </div>
            <div class="fs-actions">${{deleteButton}}</div>
          </div>
          ${{hasChildren && isExpanded ? `<div class="fs-children">${{node.children.map((child) => renderFilesystemNode(child, depth + 1)).join("")}}</div>` : ""}}
        </div>
      `;
    }}

    function diagnosticsCards(payload) {{
      const system = payload.system || {{}};
      const memory = system.memory || {{}};
      const disk = system.disk || {{}};
      const control = payload.control || {{}};
      const worker = payload.worker || {{}};
      const sessions = payload.sessions?.items || [];
      const assets = payload.vod_assets?.items || [];
      const processes = payload.processes?.top || [];
      const connectedService = control.connected_service;
      return `
        <div class="grid">
          <section class="panel">
            <h2>Worker</h2>
            <div class="stats">
              <div class="stat"><div class="label">PID</div><div class="value">${{esc(worker.pid ?? "n/a")}}</div></div>
              <div class="stat"><div class="label">Worker Uptime</div><div class="value">${{esc(fmtAgo(worker.uptime_seconds))}}</div></div>
              <div class="stat"><div class="label">CPU</div><div class="value">${{system.cpu_percent == null ? "sampling..." : `${{system.cpu_percent}}%`}}</div></div>
              <div class="stat"><div class="label">Mem</div><div class="value">${{memory.used_percent == null ? "n/a" : `${{memory.used_percent}}%`}}</div></div>
              <div class="stat"><div class="label">Disk</div><div class="value">${{disk.used_percent == null ? "n/a" : `${{disk.used_percent}}%`}}</div></div>
              <div class="stat"><div class="label">Temp</div><div class="value">${{system.thermal?.celsius == null ? "n/a" : `${{system.thermal.celsius}} C`}}</div></div>
            </div>
            <div style="margin-top:12px" class="subtle">
              Host: <code>${{esc(worker.hostname)}}</code><br>
              Python: <code>${{esc(worker.python)}}</code><br>
              Platform: <code>${{esc(worker.platform)}}</code><br>
              Watch task: <code>${{esc(taskText(worker.watch_task))}}</code><br>
              Downloads: <code>${{esc(worker.downloads_dir)}}</code><br>
              Runtime: <code>${{esc(worker.runtime_dir)}}</code><br>
              Last snapshot: <code>${{esc(fmtTime(payload.generated_at))}}</code>
            </div>
          </section>

          <section class="panel">
            <h2>System</h2>
            <div class="subtle">
              Pi uptime: <code>${{esc(fmtAgo(system.uptime_seconds))}}</code><br>
              Load avg: <code>${{esc(system.load_average ? `${{system.load_average["1m"]}} / ${{system.load_average["5m"]}} / ${{system.load_average["15m"]}}` : "n/a")}}</code><br>
              Memory: <code>${{esc(fmtBytes(memory.used_bytes))}} / ${{esc(fmtBytes(memory.total_bytes))}}</code><br>
              Disk: <code>${{esc(fmtBytes(disk.used_bytes))}} / ${{esc(fmtBytes(disk.total_bytes))}}</code><br>
              Free disk: <code>${{esc(fmtBytes(disk.free_bytes))}}</code>
            </div>
          </section>

          <section class="panel">
            <h2>Control</h2>
            <div class="subtle">
              Outbound control: <span class="pill ${{control.connected ? "ok" : "warn"}}">${{control.enabled ? (control.connected ? "connected" : "enabled") : "disabled"}}</span><br>
              Service type: <code>${{esc(control.service_type)}}</code><br>
              Connected phone: <code>${{esc(connectedService ? `${{connectedService.name}} @ ${{connectedService.host}}:${{connectedService.port}}` : "none")}}</code>
            </div>
          </section>

          <section class="panel">
            <h2>Library</h2>
            <div class="subtle">
              Signature: <code>${{esc(worker.library_signature)}}</code><br>
              Generated: <code>${{esc(fmtTime(worker.library_generated_at))}}</code><br>
              Root entries: <code>${{esc(worker.library_root_entries)}}</code><br>
              HLS sessions: <code>${{esc(payload.sessions?.count ?? 0)}}</code><br>
              VOD assets: <code>${{esc(payload.vod_assets?.count ?? 0)}}</code>
            </div>
          </section>
        </div>

        <div class="grid">
          <section class="panel">
            <h2>Top Processes</h2>
            <table>
              <thead><tr><th>PID</th><th>CPU%</th><th>MEM%</th><th>Elapsed</th><th>Command</th></tr></thead>
              <tbody>
                ${{processes.length ? processes.map((proc) => row([
                  esc(proc.pid),
                  esc(proc.cpu_percent ?? "n/a"),
                  esc(proc.memory_percent ?? "n/a"),
                  esc(proc.elapsed),
                  `<code>${{esc(proc.args || proc.command)}}</code>`
                ])).join("") : '<tr><td colspan="5" class="subtle">No process data.</td></tr>'}}
              </tbody>
            </table>
          </section>
        </div>

        <div class="grid">
          <section class="panel">
            <h2>HLS Sessions</h2>
            <table>
              <thead><tr><th>Title</th><th>State</th><th>Segments</th><th>Last Hit</th><th>Task</th></tr></thead>
              <tbody>
                ${{sessions.length ? sessions.map((session) => row([
                  `<code>${{esc(session.title)}}</code><br><span class="subtle">${{esc(session.relative_path)}}</span>`,
                  session.error
                    ? `<span class="bad">${{esc(session.error)}}</span>`
                    : `<span class="${{stateTone(session.state)}}">${{esc(session.state)}}</span><br><span class="subtle">enc=${{esc(session.encoder || "n/a")}}</span>`,
                  esc(session.buffered_segment_count),
                  `<code>${{esc(fmtAgo(session.last_access_age_seconds))}}</code><br><span class="subtle">${{esc(fmtTime(session.last_access_at))}}</span>`,
                  `<code>${{esc(taskText(session.task))}}</code><br><span class="subtle">age=${{esc(fmtAgo(session.age_seconds))}}</span>`
                ])).join("") : '<tr><td colspan="5" class="subtle">No active HLS sessions.</td></tr>'}}
              </tbody>
            </table>
          </section>

          <section class="panel">
            <h2>VOD Assets</h2>
            <table>
              <thead><tr><th>Title</th><th>State</th><th>Ready</th><th>Last Hit</th><th>Task</th></tr></thead>
              <tbody>
                ${{assets.length ? assets.map((asset) => row([
                  `<code>${{esc(asset.title)}}</code><br><span class="subtle">${{esc(asset.relative_path)}}</span>`,
                  asset.error
                    ? `<span class="bad">${{esc(asset.error)}}</span>`
                    : `<span class="${{stateTone(asset.state)}}">${{esc(asset.state)}}</span><br><span class="subtle">enc=${{esc(asset.encoder || "n/a")}}</span>`,
                  `${{esc(fmtBytes(asset.bytes_ready))}} / ${{esc(fmtBytes(asset.content_length))}}`,
                  `<code>${{esc(fmtAgo(asset.last_access_age_seconds))}}</code><br><span class="subtle">${{esc(fmtTime(asset.last_access_at))}}</span>`,
                  `<code>${{esc(taskText(asset.task))}}</code><br><span class="subtle">age=${{esc(fmtAgo(asset.age_seconds))}}</span>`
                ])).join("") : '<tr><td colspan="5" class="subtle">No active VOD assets.</td></tr>'}}
              </tbody>
            </table>
          </section>
        </div>
      `;
    }}

    function render(payload) {{
      const filesystem = payload.filesystem || {{}};
      const filesystemTree = filesystem.tree;
      const sidebar = `
        <aside class="sticky">
          <section class="panel fs-panel">
            <div class="fs-header">
              <h2>Explorer</h2>
              <div class="fs-summary subtle">
                <div><code>${{esc(filesystem.root_path || "n/a")}}</code></div>
                <div>${{esc(filesystemTree?.media_count ?? 0)}} media • ${{esc(fmtBytes(filesystemTree?.size_bytes))}}</div>
                <div>Updated ${{esc(fmtTime(filesystem.generated_at))}}</div>
              </div>
            </div>
            ${{filesystemError ? `<div class="error-box">${{esc(filesystemError)}}</div>` : ""}}
            <div class="filesystem-tree">
              ${{filesystemTree ? renderFilesystemNode(filesystemTree) : '<div class="subtle">No indexed media tree.</div>'}}
            </div>
          </section>
        </aside>
      `;
      document.getElementById("app").innerHTML = `
        <div class="layout">
          ${{sidebar}}
          <section>
            ${{diagnosticsCards(payload)}}
          </section>
        </div>
      `;

      for (const button of document.querySelectorAll("[data-toggle]")) {{
        button.addEventListener("click", () => toggleNode(button.dataset.toggle));
      }}
      for (const button of document.querySelectorAll("[data-delete]")) {{
        button.addEventListener("click", () => deleteItem(button.dataset.delete, button.dataset.label));
      }}
    }}

    async function refresh() {{
      try {{
        const response = await fetch("/diagnostics.json", {{ cache: "no-store" }});
        if (!response.ok) throw new Error(`HTTP ${{response.status}}`);
        currentPayload = await response.json();
        filesystemError = "";
        render(currentPayload);
      }} catch (error) {{
        document.getElementById("app").innerHTML = `<section class="panel"><h2>Diagnostics Error</h2><pre>${{esc(String(error))}}</pre></section>`;
      }}
    }}

    render(currentPayload);
    refresh();
    setInterval(refresh, 1500);
  </script>
</body>
</html>
"""
