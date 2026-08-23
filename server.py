#!/usr/bin/env python3
"""MoviesToQuilt — build Looking Glass quilts from a folder of videos.

Pipeline:
  1. Scan a folder for videos (mp4/mov/webm/mkv/avi).
  2. Extract every frame of every video with ffmpeg.
  3. For each frame index N, write a Looking Glass quilt JSON whose tiles are
     frame N of every video (alphabetical or inverse-alphabetical placement).
  4. Composite each quilt into a single grid image (Pillow).
  5. Encode all quilt frames into one MP4 (ffmpeg).

Looking Glass quilt format:
  { "width": cols, "height": rows, "frames": [ [tile0, tile1, ...] ] }
  Tile 0 is bottom-left; tiles fill left-to-right, bottom-to-top.
"""

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

APP_DIR = Path(__file__).resolve().parent
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}

app = FastAPI(title="MoviesToQuilt")


# ---------------------------------------------------------------- ffmpeg ---

def find_tool(name: str) -> str:
    env = os.environ.get(f"{name.upper()}_BIN")
    if env and Path(env).exists():
        return env
    found = shutil.which(name)
    if found:
        return found
    for cand in (
        Path.home() / "miniconda3" / "bin" / name,
        Path.home() / "anaconda3" / "bin" / name,
        Path("/usr/bin") / name,
        Path("/opt/homebrew/bin") / name,
    ):
        if cand.exists():
            return str(cand)
    raise HTTPException(400, f"{name} not found. Install ffmpeg (e.g. `conda install -c conda-forge ffmpeg`).")


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


def run(cmd: list[str], desc: str, job: dict | None = None) -> subprocess.CompletedProcess:
    if job:
        log(job, "$ " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-12:]
        raise RuntimeError(f"{desc} failed:\n" + "\n".join(tail))
    return proc


# ------------------------------------------------------------------ utils ---

def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def parse_rate(rate: str) -> float:
    if "/" in rate:
        num, _, den = rate.partition("/")
        den = float(den or 1)
        return float(num) / den if den else 0.0
    return float(rate or 0)


def probe_video(path: Path, job: dict | None = None) -> dict:
    proc = run(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,duration",
            "-of", "json", str(path),
        ],
        f"probe {path.name}",
        job,
    )
    data = json.loads(proc.stdout)
    st = data["streams"][0]
    fps = parse_rate(st.get("avg_frame_rate") or st.get("r_frame_rate") or "30/1")
    frames = st.get("nb_frames")
    if not frames:  # fall back to counting
        proc = run(
            [FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_frames", "-of", "json", str(path)],
            f"count frames {path.name}",
            job,
        )
        frames = json.loads(proc.stdout)["streams"][0].get("nb_read_frames")
    return {
        "name": path.name,
        "path": str(path),
        "width": st["width"],
        "height": st["height"],
        "fps": round(fps, 3),
        "frames": int(frames),
        "duration": round(float(st.get("duration") or 0), 3),
    }


def pick_grid(n: int) -> tuple[int, int]:
    """Best (cols, rows) with cols*rows >= n, closest to square, portrait-preferred."""
    best, best_score = None, None
    for cols in range(1, n + 1):
        rows = math.ceil(n / cols)
        product = cols * rows
        score = (product - n, abs(cols - rows), cols > rows, cols)
        if best_score is None or score < best_score:
            best, best_score = (cols, rows), score
    return best


# ------------------------------------------------------------------- jobs ---

JOBS: dict[str, dict] = {}
JOB_LOCK = threading.Lock()
JOBS_DIR = APP_DIR / ".jobs"


def save_job(job: dict):
    try:
        JOBS_DIR.mkdir(exist_ok=True)
        (JOBS_DIR / f"{job['id']}.json").write_text(json.dumps(job))
    except Exception:  # noqa: BLE001
        pass


def load_jobs():
    if JOBS_DIR.is_dir():
        for f in JOBS_DIR.glob("*.json"):
            try:
                job = json.loads(f.read_text())
                if job.get("status") == "running":  # interrupted by restart
                    job["status"] = "error"
                    job["message"] = "Interrupted by server restart"
                JOBS[job["id"]] = job
            except Exception:  # noqa: BLE001
                pass


def log(job: dict, msg: str):
    job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
    job["logs"] = job["logs"][-400:]


def set_state(job: dict, **kw):
    job.update(kw)


# ---------------------------------------------------------------- pipeline ---

def generate(job: dict, params: dict):
    state_log = lambda msg: log(job, msg)
    try:
        folder = Path(os.path.expanduser(params["folder"])).resolve()
        if not folder.is_dir():
            raise RuntimeError(f"Folder not found: {folder}")
        output = Path(os.path.expanduser(params.get("output") or str(folder.parent / (folder.name + "_quilt")))).resolve()
        order = params.get("order", "asc")
        scale = float(params.get("scale", 1.0))
        tile_fmt = params.get("tile_format", "jpg")
        jpeg_quality = int(params.get("jpeg_quality", 92))
        keep_frames = bool(params.get("keep_frames", True))
        keep_composites = bool(params.get("keep_composites", True))
        relative_paths = bool(params.get("relative_paths", False))
        grid_mode = params.get("grid", "auto")
        fps_override = params.get("fps") or None

        # 1. Scan ----------------------------------------------------------
        set_state(job, stage="scan", pct=2, message="Scanning folder for videos...")
        videos = sorted(
            (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS),
            key=lambda p: natural_key(p.name),
        )
        if not videos:
            raise RuntimeError(f"No videos found in {folder} (looking for {', '.join(sorted(VIDEO_EXTS))})")
        state_log(f"Found {len(videos)} videos: {', '.join(v.name for v in videos)}")

        infos = []
        for i, v in enumerate(videos):
            set_state(job, pct=2 + i / len(videos) * 4, message=f"Probing {v.name}")
            infos.append(probe_video(v, job))
        n_frames = min(i["frames"] for i in infos)
        fps = float(fps_override or infos[0]["fps"])
        if len({(i['width'], i['height']) for i in infos}) > 1:
            state_log(f"Note: mixed resolutions — scaling all tiles to {infos[0]['width']}x{infos[0]['height']}")
        if len({i['frames'] for i in infos}) > 1:
            state_log(f"Note: frame counts differ — using min = {n_frames}")
        state_log(f"Output: {fps} fps, {n_frames} frames, {len(videos)} videos")

        # 2. Grid + tile size ---------------------------------------------
        if grid_mode == "manual":
            cols, rows = int(params["cols"]), int(params["rows"])
        else:
            cols, rows = pick_grid(len(videos))
        slots = cols * rows
        if slots < len(videos):
            raise RuntimeError(f"Grid {cols}x{rows} = {slots} tiles < {len(videos)} videos. Increase grid or use Auto.")
        src_w, src_h = infos[0]["width"], infos[0]["height"]
        tw = max(2, int(round(src_w * scale)) // 2 * 2)
        th = max(2, int(round(src_h * scale)) // 2 * 2)
        state_log(f"Quilt grid: {cols}x{rows} ({slots} slots), tile {tw}x{th}, order: {order}")

        # 3. Output layout ---------------------------------------------------
        (output / "frames").mkdir(parents=True, exist_ok=True)
        (output / "quilts").mkdir(parents=True, exist_ok=True)
        (output / "quilt_frames").mkdir(parents=True, exist_ok=True)

        # 4. Extract frames --------------------------------------------------
        frame_ext = "jpg" if tile_fmt == "jpg" else "png"
        video_frames: dict[str, list[Path]] = {}
        for i, (v, info) in enumerate(zip(videos, infos)):
            vdir = output / "frames" / Path(v.name).stem
            vdir.mkdir(parents=True, exist_ok=True)
            set_state(job, stage="extract", pct=6 + i / len(videos) * 50,
                      message=f"Extracting frames: {v.name} ({i + 1}/{len(videos)})")
            q = ["-qscale:v", str(max(2, 10 - jpeg_quality // 10))] if tile_fmt == "jpg" else []
            run(
                [FFMPEG, "-y", "-v", "error", "-i", str(v), "-frames:v", str(n_frames),
                 "-vf", f"scale={tw}:{th}", *q,
                 str(vdir / f"frame_%05d.{frame_ext}")],
                f"extract {v.name}",
                job,
            )
            files = sorted(vdir.glob(f"frame_*.{frame_ext}"))
            if len(files) < n_frames:
                state_log(f"Warning: {v.name} yielded {len(files)} frames (expected {n_frames})")
            video_frames[v.name] = files
        state_log(f"Extracted {len(videos)} x {n_frames} frames")

        # 5. Quilt order -----------------------------------------------------
        ordered = [v.name for v in videos] if order == "asc" else [v.name for v in reversed(videos)]
        # slot p (0 = bottom-left) -> video name; even distribution when slots > n
        slot_video = [ordered[(p * len(ordered)) // slots] for p in range(slots)]

        # 6. Quilt JSONs + composites -----------------------------------------
        base = folder.name
        aspect = tw / th
        for f in range(1, n_frames + 1):
            if f % 5 == 1 or f == n_frames:
                set_state(job, stage="quilt", pct=56 + (f / n_frames) * 30,
                          message=f"Building quilt frame {f}/{n_frames}")
            tiles = [video_frames[nm][f - 1] for nm in slot_video]
            # quilt JSON: position 0 = bottom-left
            if relative_paths:
                paths = [str(t.relative_to(output)) for t in tiles]
            else:
                paths = [str(t.resolve()) for t in tiles]
            quilt = {"width": cols, "height": rows, "frames": [paths]}
            (output / "quilts" / f"frame_{f:05d}.json").write_text(json.dumps(quilt, indent=2))

            # composite: image row 0 (top) = top quilt row
            comp = Image.new("RGB", (cols * tw, rows * th), "black")
            for p, tile in enumerate(tiles):
                r_from_bottom = p // cols
                c = p % cols
                y = (rows - 1 - r_from_bottom) * th
                x = c * tw
                with Image.open(tile) as im:
                    comp.paste(im.convert("RGB"), (x, y))
            comp.save(output / "quilt_frames" / f"frame_{f:05d}.png")

        # 7. Encode MP4 ---------------------------------------------------------
        mp4_name = f"{base}_quilt_qs{cols}x{rows}a{aspect:.4f}.mp4"
        mp4_path = output / mp4_name
        set_state(job, stage="encode", pct=88, message="Encoding MP4...")
        run(
            [FFMPEG, "-y", "-v", "error", "-framerate", str(fps),
             "-i", str(output / "quilt_frames" / f"frame_%05d.png"),
             "-c:v", "libx264", "-preset", "medium", "-crf", "18",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4_path)],
            "encode mp4",
            job,
        )
        state_log(f"MP4 written: {mp4_path}")

        # 8. Cleanup -------------------------------------------------------------
        if not keep_frames:
            shutil.rmtree(output / "frames", ignore_errors=True)
        if not keep_composites:
            shutil.rmtree(output / "quilt_frames", ignore_errors=True)

        set_state(
            job, stage="done", status="done", pct=100, message="Done!",
            results={
                "output": str(output),
                "mp4": str(mp4_path),
                "mp4_name": mp4_name,
                "quilt_count": n_frames,
                "grid": {"cols": cols, "rows": rows, "slots": slots},
                "tile": {"width": tw, "height": th},
                "fps": fps,
                "frames": n_frames,
                "video_count": len(videos),
                "order": order,
                "videos": [i["name"] for i in infos],
            },
        )
        save_job(job)
    except Exception as e:  # noqa: BLE001
        set_state(job, stage="error", status="error", pct=100,
                  message=f"Error: {e}", error=str(e))
        save_job(job)


# ---------------------------------------------------------------- endpoints ---

class ScanReq(dict):
    pass


@app.get("/api/health")
def health():
    return {"ok": True, "ffmpeg": FFMPEG, "ffprobe": FFPROBE}


@app.post("/api/scan")
def scan(body: dict):
    folder = Path(os.path.expanduser(body.get("folder", ""))).resolve()
    if not folder.is_dir():
        raise HTTPException(400, f"Folder not found: {folder}")
    videos = sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS),
        key=lambda p: natural_key(p.name),
    )
    infos = [probe_video(v) for v in videos]
    return {"folder": str(folder), "videos": infos, "grid_suggestion": pick_grid(len(infos)) if infos else None}


@app.post("/api/generate")
def generate_endpoint(body: dict):
    with JOB_LOCK:
        active = [j for j in JOBS.values() if j["status"] == "running"]
        if active:
            raise HTTPException(409, "A job is already running. Wait for it to finish.")
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {
            "id": job_id, "status": "running", "stage": "start", "pct": 0,
            "message": "Starting...", "logs": [], "results": None, "error": None,
            "started_at": time.time(),
        }
    t = threading.Thread(target=generate, args=(JOBS[job_id], body), daemon=True)
    t.start()
    return {"job_id": job_id}


@app.get("/api/job/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Unknown job")
    return job


@app.get("/api/download/{job_id}/{filename:path}")
def download(job_id: str, filename: str):
    job = JOBS.get(job_id)
    if not job or not job.get("results"):
        raise HTTPException(404, "Job has no results yet")
    out = Path(job["results"]["output"])
    p = (out / filename).resolve()
    if not p.is_file() or out not in p.parents:
        raise HTTPException(404, f"File not found: {filename}")
    return FileResponse(p, filename=p.name)


@app.get("/api/open_folder/{job_id}")
def open_folder(job_id: str):
    job = JOBS.get(job_id)
    if not job or not job.get("results"):
        raise HTTPException(404, "Job has no results yet")
    out = job["results"]["output"]
    opener = "open" if os.uname().sysname == "Darwin" else "xdg-open"
    subprocess.Popen([opener, out], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "path": out}


@app.exception_handler(Exception)
def unhandled(e: Exception):
    return JSONResponse(500, {"detail": str(e)})


app.mount("/", StaticFiles(directory=str(APP_DIR / "static"), html=True), name="static")

load_jobs()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8321))
    print(f"\n  MoviesToQuilt running at  http://localhost:{port}\n")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
