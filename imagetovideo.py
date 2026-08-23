#!/usr/bin/env python3
"""
Image Slideshow to Video (macOS)
Creates an MP4 slideshow from a folder of images using FFmpeg.
Provides a modern macOS web-based GUI with native folder pickers and drag-and-drop.
"""

from __future__ import annotations

import html
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

SUPPORTED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".webp",
}


def find_default_ffmpeg() -> str:
    """Find the best default path for FFmpeg on macOS."""
    candidates = [
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        shutil.which("ffmpeg") or "",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "/opt/homebrew/bin/ffmpeg"


def run_applescript(script: str) -> Optional[str]:
    """Execute AppleScript safely and return standard output."""
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception as e:
        print(f"AppleScript error: {e}", file=sys.stderr)
    return None


def applescript_choose_folder(prompt: str = "Select folder containing images", default_path: str = "") -> str:
    """Prompt the user to choose a folder using native macOS dialog."""
    escaped_prompt = prompt.replace("\\", "\\\\").replace('"', '\\"')
    if default_path and os.path.isdir(default_path):
        escaped_default = default_path.replace("\\", "/").replace('"', '\\"')
        loc_clause = f' default location POSIX file "{escaped_default}"'
    else:
        loc_clause = ""

    script = (
        'tell application "System Events"\n'
        '  activate\n'
        'end tell\n'
        f'set chosenFolder to choose folder with prompt "{escaped_prompt}"{loc_clause}\n'
        'return POSIX path of chosenFolder'
    )
    res = run_applescript(script)
    return res or ""


def applescript_choose_file(prompt: str = "Select FFmpeg executable", default_path: str = "") -> str:
    """Prompt the user to choose a file using native macOS dialog."""
    escaped_prompt = prompt.replace("\\", "\\\\").replace('"', '\\"')
    if default_path and os.path.exists(default_path):
        default_dir = str(Path(default_path).parent) if os.path.isfile(default_path) else default_path
        escaped_default = default_dir.replace("\\", "/").replace('"', '\\"')
        loc_clause = f' default location POSIX file "{escaped_default}"'
    else:
        loc_clause = ""

    script = (
        'tell application "System Events"\n'
        '  activate\n'
        'end tell\n'
        f'set chosenFile to choose file with prompt "{escaped_prompt}"{loc_clause}\n'
        'return POSIX path of chosenFile'
    )
    res = run_applescript(script)
    return res or ""


def get_image_files(folder: str) -> List[Path]:
    """Return sorted list of supported images in folder."""
    p = Path(folder).expanduser()
    if not p.is_dir():
        return []

    images = [
        f for f in p.iterdir()
        if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    # Sort alphabetically (case-insensitive)
    return sorted(images, key=lambda x: x.name.casefold())


def write_concat_list(list_path: Path, files: List[Path], fps: float) -> None:
    """Write FFmpeg concat demuxer file."""
    duration = 1.0 / fps if fps > 0 else 1.0 / 30.0
    lines: List[str] = []
    for file in files:
        escaped = file.as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        lines.append(f"duration {duration:.6f}")

    # Repeat last file to ensure FFmpeg renders final frame properly
    if files:
        escaped_last = files[-1].as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped_last}'")

    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_scale_filter(scale: str) -> str:
    """Build FFmpeg scale filter string."""
    scale = scale.strip()
    if not scale or scale == "100%":
        return "scale=iw:ih"

    if ":" in scale:
        parts = [p.strip() for p in scale.split(":", 1)]
        if len(parts) == 2 and parts[0] and parts[1]:
            w, h = parts[0], parts[1]
            return f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"

    if scale.endswith("%"):
        try:
            percent = float(scale[:-1])
            if percent > 0:
                if math.isclose(percent, 100.0, rel_tol=0.0, abs_tol=0.0001):
                    return "scale=iw:ih"
                factor = percent / 100.0
                return f"scale=iw*{factor:.6f}:ih*{factor:.6f}"
        except ValueError:
            pass

    try:
        width_num = float(scale)
        if width_num > 0:
            return f"scale={width_num}:-1"
    except ValueError:
        pass

    return f"scale={scale}"


def add_compression_args(args: List[str], compression: str) -> None:
    """Add CRF or bitrate arguments to FFmpeg."""
    comp = compression.strip()
    if not comp:
        comp = "28"

    if comp.lower().startswith("crf="):
        args.extend(["-crf", comp[4:]])
        return

    try:
        float(comp)
        args.extend(["-crf", comp])
        return
    except ValueError:
        pass

    # Treat as bitrate like 4M or 800k
    args.extend(["-b:v", comp])


def build_ffmpeg_args(concat_list_path: Path, output_path: str, scale: str, compression: str) -> List[str]:
    """Construct FFmpeg CLI arguments."""
    args = [
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list_path),
    ]

    scale_filter = build_scale_filter(scale)
    if scale_filter:
        args.extend(["-vf", scale_filter])

    args.extend([
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-vsync", "vfr",
        "-movflags", "+faststart",
    ])

    add_compression_args(args, compression)
    args.append(output_path)
    return args


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Images to Video - macOS Slideshow</title>
  <style>
    :root {
      --bg: #0f1117;
      --card-bg: rgba(26, 29, 38, 0.85);
      --card-border: rgba(255, 255, 255, 0.1);
      --primary: #0a84ff;
      --primary-hover: #0070e0;
      --accent: #30d158;
      --text: #f5f5f7;
      --text-muted: #86868b;
      --input-bg: rgba(255, 255, 255, 0.06);
      --input-border: rgba(255, 255, 255, 0.15);
      --terminal-bg: #090a0f;
    }

    @media (prefers-color-scheme: light) {
      :root {
        --bg: #f2f2f7;
        --card-bg: rgba(255, 255, 255, 0.9);
        --card-border: rgba(0, 0, 0, 0.08);
        --primary: #0071e3;
        --primary-hover: #005bb5;
        --accent: #34c759;
        --text: #1d1d1f;
        --text-muted: #6e6e73;
        --input-bg: rgba(0, 0, 0, 0.03);
        --input-border: rgba(0, 0, 0, 0.12);
        --terminal-bg: #1c1c1e;
      }
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Helvetica Neue", sans-serif;
      background: var(--bg);
      color: var(--text);
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: flex-start;
      padding: 30px 15px;
      -webkit-font-smoothing: antialiased;
    }

    .container {
      width: 100%;
      max-width: 680px;
      background: var(--card-bg);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid var(--card-border);
      border-radius: 20px;
      box-shadow: 0 16px 40px rgba(0, 0, 0, 0.25);
      padding: 28px;
    }

    .header {
      text-align: center;
      margin-bottom: 24px;
    }

    .header h1 {
      font-size: 24px;
      font-weight: 700;
      letter-spacing: -0.5px;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 10px;
    }

    .header p {
      font-size: 13px;
      color: var(--text-muted);
      margin-top: 4px;
    }

    .dropzone {
      border: 2px dashed var(--primary);
      border-radius: 14px;
      padding: 24px 16px;
      text-align: center;
      background: var(--input-bg);
      cursor: pointer;
      transition: all 0.2s ease;
      margin-bottom: 18px;
    }

    .dropzone.dragover {
      background: rgba(10, 132, 255, 0.15);
      border-color: #5ac8fa;
      transform: scale(1.01);
    }

    .dropzone-icon {
      font-size: 36px;
      margin-bottom: 8px;
    }

    .dropzone-title {
      font-size: 15px;
      font-weight: 600;
    }

    .dropzone-subtitle {
      font-size: 12px;
      color: var(--text-muted);
      margin-top: 4px;
    }

    .scan-info {
      display: none;
      background: rgba(52, 199, 89, 0.15);
      border: 1px solid rgba(52, 199, 89, 0.3);
      color: var(--accent);
      padding: 10px 14px;
      border-radius: 10px;
      font-size: 13px;
      font-weight: 500;
      margin-bottom: 18px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }

    .form-group {
      margin-bottom: 16px;
    }

    .form-group label {
      display: block;
      font-size: 12px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--text-muted);
      margin-bottom: 6px;
    }

    .input-row {
      display: flex;
      gap: 8px;
    }

    input, select {
      flex: 1;
      background: var(--input-bg);
      border: 1px solid var(--input-border);
      color: var(--text);
      font-size: 14px;
      padding: 10px 12px;
      border-radius: 10px;
      outline: none;
      transition: border-color 0.2s;
    }

    input:focus, select:focus {
      border-color: var(--primary);
    }

    .btn-secondary {
      background: var(--input-bg);
      border: 1px solid var(--input-border);
      color: var(--text);
      padding: 0 14px;
      font-size: 13px;
      font-weight: 500;
      border-radius: 10px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      white-space: nowrap;
      transition: all 0.15s;
    }

    .btn-secondary:hover {
      background: rgba(255, 255, 255, 0.12);
    }

    .grid-2 {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
    }

    .grid-3 {
      display: grid;
      grid-template-columns: 1fr 1fr 1fr;
      gap: 12px;
    }

    .btn-primary {
      width: 100%;
      background: var(--primary);
      color: #ffffff;
      border: none;
      font-size: 16px;
      font-weight: 600;
      padding: 14px;
      border-radius: 12px;
      cursor: pointer;
      margin-top: 10px;
      display: flex;
      justify-content: center;
      align-items: center;
      gap: 8px;
      transition: background 0.2s, transform 0.1s;
    }

    .btn-primary:hover:not(:disabled) {
      background: var(--primary-hover);
      transform: translateY(-1px);
    }

    .btn-primary:disabled {
      opacity: 0.6;
      cursor: not-allowed;
    }

    .terminal-box {
      display: none;
      margin-top: 20px;
      background: var(--terminal-bg);
      border-radius: 12px;
      border: 1px solid var(--card-border);
      overflow: hidden;
    }

    .terminal-header {
      background: rgba(255, 255, 255, 0.05);
      padding: 8px 12px;
      font-size: 11px;
      color: var(--text-muted);
      font-weight: 600;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }

    .terminal-content {
      font-family: "SF Mono", Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
      line-height: 1.5;
      padding: 12px;
      max-height: 180px;
      overflow-y: auto;
      color: #4cd964;
      white-space: pre-wrap;
      word-break: break-all;
    }

    .success-actions {
      display: none;
      margin-top: 14px;
      display: flex;
      gap: 10px;
    }

    .success-actions button {
      flex: 1;
      padding: 12px;
      font-size: 13px;
      font-weight: 600;
      border-radius: 10px;
      border: none;
      cursor: pointer;
      transition: opacity 0.15s;
    }

    .btn-reveal {
      background: #30d158;
      color: white;
    }

    .btn-open {
      background: var(--primary);
      color: white;
    }

    .spinner {
      display: inline-block;
      width: 16px;
      height: 16px;
      border: 2px solid rgba(255, 255, 255, 0.3);
      border-radius: 50%;
      border-top-color: white;
      animation: spin 0.8s ease-in-out infinite;
    }

    @keyframes spin {
      to { transform: rotate(360deg); }
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <h1>🎬 Images to Video</h1>
      <p>Render a high quality MP4 slideshow from image folders using FFmpeg</p>
    </div>

    <!-- Drop Zone -->
    <div class="dropzone" id="dropzone">
      <div class="dropzone-icon">📁</div>
      <div class="dropzone-title">Click to Choose Folder or Drag & Drop Here</div>
      <div class="dropzone-subtitle">Supports JPG, PNG, WEBP, BMP, GIF, TIFF</div>
    </div>

    <div class="scan-info" id="scanInfo" style="display: none;">
      <span id="scanText">Found 0 images</span>
      <button class="btn-secondary" style="padding: 4px 8px; font-size: 11px;" onclick="rescanFolder()">Refresh</button>
    </div>

    <!-- Folder Path Input -->
    <div class="form-group">
      <label for="folderPath">Input Images Folder</label>
      <div class="input-row">
        <input type="text" id="folderPath" placeholder="/Users/mike/Pictures/Slides" />
        <button class="btn-secondary" onclick="browseFolder()">Browse...</button>
      </div>
    </div>

    <!-- FFmpeg Path -->
    <div class="form-group">
      <label for="ffmpegPath">FFmpeg Executable Path</label>
      <div class="input-row">
        <input type="text" id="ffmpegPath" value="/opt/homebrew/bin/ffmpeg" />
        <button class="btn-secondary" onclick="browseFfmpeg()">Browse...</button>
      </div>
    </div>

    <!-- Output Filename -->
    <div class="form-group">
      <label for="outputFilename">Output MP4 Filename / Path</label>
      <input type="text" id="outputFilename" placeholder="combined-video.mp4" />
    </div>

    <!-- Video Settings Grid -->
    <div class="grid-3">
      <div class="form-group">
        <label for="fps">Frame Rate (FPS)</label>
        <select id="fps">
          <option value="30" selected>30 fps</option>
          <option value="60">60 fps</option>
          <option value="24">24 fps (Cinema)</option>
          <option value="1">1 fps (1s / slide)</option>
          <option value="0.5">0.5 fps (2s / slide)</option>
          <option value="0.2">0.2 fps (5s / slide)</option>
        </select>
      </div>

      <div class="form-group">
        <label for="scale">Resolution / Scale</label>
        <select id="scale">
          <option value="100%" selected>Original (100%)</option>
          <option value="1920:1080">1080p (1920×1080)</option>
          <option value="1280:720">720p (1280×720)</option>
          <option value="3840:2160">4K (3840×2160)</option>
          <option value="75%">75% Scale</option>
          <option value="50%">50% Scale</option>
        </select>
      </div>

      <div class="form-group">
        <label for="compression">Compression / Quality</label>
        <select id="compression">
          <option value="28" selected>Fast / Small (CRF 28)</option>
          <option value="23">Balanced (CRF 23)</option>
          <option value="18">High Quality (CRF 18)</option>
          <option value="4M">4 Mbps Bitrate</option>
          <option value="8M">8 Mbps Bitrate</option>
        </select>
      </div>
    </div>

    <!-- Render Button -->
    <button class="btn-primary" id="renderBtn" onclick="startRender()">
      <span>Create MP4 Video</span>
    </button>

    <!-- Success actions -->
    <div class="success-actions" id="successActions" style="display: none;">
      <button class="btn-reveal" onclick="revealOutput()">📂 Reveal in Finder</button>
      <button class="btn-open" onclick="openOutput()">▶️ Play Video</button>
    </div>

    <!-- Terminal Box -->
    <div class="terminal-box" id="terminalBox">
      <div class="terminal-header">
        <span>FFmpeg Console Output</span>
        <span id="renderStatus">Idle</span>
      </div>
      <div class="terminal-content" id="terminalLog"></div>
    </div>
  </div>

  <script>
    let lastGeneratedPath = "";

    const dropzone = document.getElementById("dropzone");
    const folderInput = document.getElementById("folderPath");
    const ffmpegInput = document.getElementById("ffmpegPath");
    const outputInput = document.getElementById("outputFilename");
    const fpsSelect = document.getElementById("fps");
    const scaleSelect = document.getElementById("scale");
    const compSelect = document.getElementById("compression");
    const scanInfo = document.getElementById("scanInfo");
    const scanText = document.getElementById("scanText");
    const renderBtn = document.getElementById("renderBtn");
    const terminalBox = document.getElementById("terminalBox");
    const terminalLog = document.getElementById("terminalLog");
    const renderStatus = document.getElementById("renderStatus");
    const successActions = document.getElementById("successActions");

    // Load defaults on start
    window.addEventListener("DOMContentLoaded", async () => {
      try {
        const res = await fetch("/api/defaults");
        const data = await res.json();
        if (data.default_ffmpeg) ffmpegInput.value = data.default_ffmpeg;
        if (data.default_folder) {
          folderInput.value = data.default_folder;
          scanFolder(data.default_folder);
        }
      } catch (e) {
        console.error(e);
      }
    });

    // Native macOS folder picker
    async function browseFolder() {
      try {
        const res = await fetch("/api/choose_folder", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ current: folderInput.value })
        });
        const data = await res.json();
        if (data.path) {
          folderInput.value = data.path;
          scanFolder(data.path);
        }
      } catch (err) {
        alert("Could not open folder picker: " + err);
      }
    }

    // Native macOS file picker for FFmpeg
    async function browseFfmpeg() {
      try {
        const res = await fetch("/api/choose_file", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ current: ffmpegInput.value })
        });
        const data = await res.json();
        if (data.path) {
          ffmpegInput.value = data.path;
        }
      } catch (err) {
        alert("Could not open file picker: " + err);
      }
    }

    // Scan folder for images
    async function scanFolder(folder) {
      if (!folder) return;
      try {
        const res = await fetch("/api/scan_folder", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ folder })
        });
        const data = await res.json();
        if (data.count !== undefined) {
          scanInfo.style.display = "flex";
          scanText.innerText = `Found ${data.count} image(s) in folder`;
          if (!outputInput.value || outputInput.value === "combined-video.mp4") {
            outputInput.value = data.default_output || "combined-video.mp4";
          }
        }
      } catch (e) {
        console.error(e);
      }
    }

    function rescanFolder() {
      scanFolder(folderInput.value);
    }

    folderInput.addEventListener("change", () => {
      scanFolder(folderInput.value);
    });

    // Dropzone interaction
    dropzone.addEventListener("click", browseFolder);

    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });

    dropzone.addEventListener("dragleave", () => {
      dropzone.classList.remove("dragover");
    });

    dropzone.addEventListener("drop", async (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");

      // Handle items if dropped
      if (e.dataTransfer.items && e.dataTransfer.items.length > 0) {
        const item = e.dataTransfer.items[0];
        const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
        if (entry && entry.isDirectory) {
          // Send to backend via text or trigger picker
          browseFolder();
          return;
        }
      }
      browseFolder();
    });

    // Start FFmpeg Render
    async function startRender() {
      const folder = folderInput.value.trim();
      const ffmpeg = ffmpegInput.value.trim();
      const outputName = outputInput.value.trim();
      const fps = fpsSelect.value;
      const scale = scaleSelect.value;
      const compression = compSelect.value;

      if (!folder) {
        alert("Please specify or select an image folder.");
        return;
      }
      if (!ffmpeg) {
        alert("Please specify the FFmpeg executable path.");
        return;
      }

      renderBtn.disabled = true;
      renderBtn.innerHTML = '<span class="spinner"></span> Rendering Video...';
      terminalBox.style.display = "block";
      terminalLog.innerText = "Starting render process...\\n";
      renderStatus.innerText = "Rendering...";
      successActions.style.display = "none";

      try {
        const res = await fetch("/api/render", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            folder,
            ffmpeg,
            output_name: outputName,
            fps,
            scale,
            compression
          })
        });

        const data = await res.json();
        if (data.error) {
          terminalLog.innerText += "\\nERROR:\\n" + data.error;
          renderStatus.innerText = "Failed";
          alert("Render failed: " + data.error);
        } else {
          lastGeneratedPath = data.output_path;
          terminalLog.innerText += "\\n" + (data.log || "Completed successfully!");
          terminalLog.innerText += `\\n\\nOutput saved to: ${data.output_path}`;
          renderStatus.innerText = "Success";
          successActions.style.display = "flex";
        }
      } catch (err) {
        terminalLog.innerText += "\\nNetwork / execution error: " + err;
        renderStatus.innerText = "Error";
      } finally {
        renderBtn.disabled = false;
        renderBtn.innerHTML = "<span>Create MP4 Video</span>";
        terminalLog.scrollTop = terminalLog.scrollHeight;
      }
    }

    async function revealOutput() {
      if (!lastGeneratedPath) return;
      await fetch("/api/reveal", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: lastGeneratedPath })
      });
    }

    async function openOutput() {
      if (!lastGeneratedPath) return;
      await fetch("/api/open_file", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: lastGeneratedPath })
      });
    }
  </script>
</body>
</html>
"""


class SlideshowRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Keep terminal output clean
        pass

    def _send_json(self, data: Dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/defaults":
            def_folder = "/Users/mike/Pictures/Slides"
            if not os.path.exists(def_folder):
                user_pics = os.path.expanduser("~/Pictures")
                def_folder = user_pics if os.path.isdir(user_pics) else ""
            self._send_json({
                "default_ffmpeg": find_default_ffmpeg(),
                "default_folder": def_folder,
            })
        else:
            self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        content_len = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"
        try:
            payload = json.loads(raw_body)
        except Exception:
            payload = {}

        if parsed.path == "/api/choose_folder":
            current = payload.get("current", "")
            chosen = applescript_choose_folder(default_path=current)
            self._send_json({"path": chosen})

        elif parsed.path == "/api/choose_file":
            current = payload.get("current", "")
            chosen = applescript_choose_file(default_path=current)
            self._send_json({"path": chosen})

        elif parsed.path == "/api/scan_folder":
            folder = payload.get("folder", "")
            images = get_image_files(folder)
            folder_name = Path(folder).name if folder else "combined-video"
            default_out = f"{folder_name}.mp4"
            self._send_json({
                "count": len(images),
                "images": [img.name for img in images[:50]],
                "default_output": default_out,
            })

        elif parsed.path == "/api/reveal":
            path = payload.get("path", "")
            if path and os.path.exists(path):
                subprocess.run(["open", "-R", path], check=False)
            self._send_json({"ok": True})

        elif parsed.path == "/api/open_file":
            path = payload.get("path", "")
            if path and os.path.exists(path):
                subprocess.run(["open", path], check=False)
            self._send_json({"ok": True})

        elif parsed.path == "/api/render":
            folder = payload.get("folder", "").strip()
            ffmpeg_bin = payload.get("ffmpeg", "").strip()
            output_name = payload.get("output_name", "").strip()
            fps_str = payload.get("fps", "30").strip()
            scale = payload.get("scale", "100%").strip()
            compression = payload.get("compression", "28").strip()

            if not os.path.isdir(folder):
                self._send_json({"error": f"Folder does not exist: {folder}"}, status=400)
                return

            if not os.path.isfile(ffmpeg_bin):
                self._send_json({"error": f"FFmpeg executable not found at: {ffmpeg_bin}"}, status=400)
                return

            images = get_image_files(folder)
            if not images:
                self._send_json({"error": f"No supported images found in: {folder}"}, status=400)
                return

            try:
                fps = float(fps_str)
            except ValueError:
                fps = 30.0

            if not output_name:
                output_name = f"{Path(folder).name or 'combined-video'}.mp4"
            if not output_name.lower().endswith(".mp4"):
                output_name += ".mp4"

            if os.path.isabs(output_name):
                output_path = output_name
            else:
                output_path = str((Path(folder) / output_name).resolve())

            # Temp concat file
            cache_dir = Path.home() / "Library" / "Caches" / "ffmpeg-images"
            cache_dir.mkdir(parents=True, exist_ok=True)
            temp_list = cache_dir / f"concat-{os.getpid()}-{int(time.time())}.txt"
            write_concat_list(temp_list, images, fps)

            # Ensure output folder exists
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)

            ffmpeg_args = build_ffmpeg_args(temp_list, output_path, scale, compression)
            cmd_display = f"{ffmpeg_bin} {shlex.join(ffmpeg_args)}"

            try:
                proc = subprocess.run(
                    [ffmpeg_bin, *ffmpeg_args[1:]],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except Exception as e:
                self._send_json({"error": f"Failed to execute FFmpeg: {e}"}, status=500)
                return

            if proc.returncode != 0:
                err_log = proc.stderr.strip() or proc.stdout.strip() or f"Exited with code {proc.returncode}"
                self._send_json({"error": err_log, "log": f"Command: {cmd_display}\n\n{err_log}"}, status=500)
                return

            self._send_json({
                "ok": True,
                "output_path": output_path,
                "log": f"Command:\n{cmd_display}\n\nProcessed {len(images)} images at {fps} fps.\nOutput file size: {os.path.getsize(output_path) / (1024*1024):.2f} MB",
            })
        else:
            self.send_error(404, "Not Found")


def start_app(port: int = 8765) -> None:
    """Start the local GUI web server and open the browser."""
    server_address = ("127.0.0.1", port)
    try:
        httpd = ThreadingHTTPServer(server_address, SlideshowRequestHandler)
    except OSError:
        # Fallback to random ephemeral port
        server_address = ("127.0.0.1", 0)
        httpd = ThreadingHTTPServer(server_address, SlideshowRequestHandler)

    actual_port = httpd.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"

    print("=" * 60)
    print("  🎬 Images to Video Slideshow Maker")
    print(f"  App running at: {url}")
    print("  Press Ctrl+C in this terminal to quit.")
    print("=" * 60)

    # Open browser automatically
    threading.Thread(target=lambda: (time.sleep(0.4), webbrowser.open(url)), daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    start_app()

