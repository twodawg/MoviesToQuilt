# MoviesToQuilt

A local web app that turns a folder of videos into **Looking Glass quilts** — one quilt per
frame — plus a single MP4 of all the quilt frames.

For each frame index *N*, the app takes frame *N* of **every** video in the folder and tiles
them into a Looking Glass quilt (bottom-left tile = first video, filling left→right,
bottom→top — the Looking Glass standard). It writes:

- `quilts/frame_NNNNN.json` — one quilt JSON per frame, in the Looking Glass format
  (`{"width": cols, "height": rows, "frames": [[tile paths...]]}`)
- `quilt_frames/frame_NNNNN.png` — each quilt rendered as one composite grid image
- `<folder>_quilt_qs{cols}x{rows}a{aspect}.mp4` — all quilt frames encoded into one video
  (ffmpeg `libx264`, same fps as the source videos)

## Requirements

- Python 3.10+ — `pip install -r requirements.txt` (installs `fastapi`, `uvicorn`, `pillow`)
- `ffmpeg` + `ffprobe` on PATH (e.g. `conda install -c conda-forge ffmpeg` or `brew install ffmpeg`)

## Run

```bash
./run.sh            # -> http://localhost:8321
PORT=9000 ./run.sh  # custom port
```

Then open http://localhost:8321 and point it at your video folder
(e.g. `~/Downloads/Front/fdanyone/Alysa/videos/dense`).

## Settings

| Setting | Default | Notes |
|---|---|---|
| Grid | Auto | Auto picks the closest-to-square grid that fits the video count (20 videos → 4×5). Manual lets you set columns × rows; extra tiles are filled by evenly re-using videos. |
| Placement order | Alphabetical | Alphabetical: video 1 → bottom-left tile … video N → top-right. Inverse reverses the placement (video N → bottom-left). |
| Tile scale | 1.0 | Frames are scaled to this fraction of native size before tiling. 0.5 halves each tile's resolution (much smaller output). |
| Frame format | JPG q92 | JPG keeps disk usage low; PNG is lossless. The quilt JSONs reference these files. |
| Output fps | auto | Defaults to the first video's fps; override if needed. |
| Output folder | `<video folder>_quilt` | Where `frames/`, `quilts/`, `quilt_frames/` and the MP4 are written. |
| Keep frames / composites | on | Uncheck to delete intermediate files after the MP4 is encoded. |
| Relative paths | off | Quilt JSON tile paths are absolute by default; check for paths relative to the output folder. |

## Output layout

```
<output>/
├── frames/<video_stem>/frame_00001.jpg   # extracted frames (referenced by quilt JSONs)
├── quilts/frame_00001.json               # Looking Glass quilt per frame
├── quilt_frames/frame_00001.png          # composite grid image per frame (.jpg in the web build)
└── dense_quilt_qs4x5a0.5500.mp4          # the quilt video
```

MP4 names follow the Looking Glass convention `qs{cols}x{rows}a{aspect}` so Looking Glass
Studio can infer the grid and tile aspect ratio.

## Web version (browser-only, no server)

`web/` is a fully client-side version of the same app — no Python, no ffmpeg. All
scanning, frame extraction, quilting, and MP4 encoding happen in your browser
(HTML5 video + canvas + WebCodecs). Nothing leaves your machine except the files
you pick.

- **Run locally:** any static server works, e.g.
  ```bash
  cd web && python -m http.server 8322   # -> http://localhost:8322
  ```
  (or `npx serve web`). A plain `file://` open also works in most browsers.
- **Host on GitHub Pages:** push the repo and enable Pages (Settings → Pages →
  Source: GitHub Actions). The included `.github/workflows/pages.yml` deploys the
  `web/` folder automatically on every push to `main`. Your app goes live at
  `https://<user>.github.io/<repo>/`.
- **Best in Chrome/Edge** (File System Access API writes files straight to disk).
  Firefox/Safari work through the drag-and-drop / file-input path and offer the
  results as downloads plus a single ZIP.
- **MP4 encoding** uses WebCodecs (`VideoEncoder` + the bundled `mp4-muxer`); if
  WebCodecs is unavailable it falls back to `MediaRecorder` (WebM).
- **Full-res MP4 download + lightweight preview:** the download link delivers
  a full-resolution MP4 (H.264 if it fits, else **HEVC**, else AV1, else VP9 —
  each test-encoded with a real frame to confirm the browser can produce it),
  while the on-page `<video>` plays a lighter H.264 preview so the page stays
  snappy. H.264 caps the coded area at ~6.3 MP (level 5.2); when the quilt is
  bigger than that (e.g. 4×5 tiles of 704×1280 = 18 MP), the download falls
  back to full-res HEVC/AV1/VP9 and the preview is downscaled to fit H.264.
  HEVC (H.265) is preferred for the download because it's the only large-res
  codec that plays natively in **both QuickTime and VLC** (VP9/AV1 are
  VLC-friendly fallbacks for browsers without a HEVC encoder). The quilt PNG
  composites and the per-frame `frames/` are always full-resolution, so the
  Looking Glass output is unaffected.
- **Download all (ZIP):** bundles every frame, quilt JSON, composite, and the
  MP4 into one archive. It uses **STORE** compression (no re-compressing the
  already-compressed JPG/PNG/MP4) and **JPEG composites** (the full-res quilt
  stills, ~10× smaller than PNG), so even a 20-video project (~0.8 GB) zips in
  seconds instead of hanging. A live percentage shows on the button while it
  builds.

### Browser vs. local-server version

| | `web/` (browser) | local server (`run.sh`) |
|---|---|---|
| Runs | entirely in the browser | Python + ffmpeg on your machine |
| Frame extraction | HTML5 video seek + canvas draw | ffmpeg decode |
| MP4 | WebCodecs (H.264) or MediaRecorder (WebM) | ffmpeg `libx264` |
| Output | written to disk (Chrome) or downloaded | written to disk |
| Setup | none — open the page | Python + ffmpeg |

Both produce the same output layout and MP4 naming convention, so results are
interchangeable with Looking Glass Studio.

### Browser version performance & memory

Measured in headless Chrome (20 videos × 121 frames, 704×1280, ~4 s each):
scan ~80 s, frame extraction ~5.5 min (4-way parallel), quilts + composites
~1.5 min, MP4 encode ~1 min — **~10 min total** for a 20-video project. A small
4-video project takes ~15 s.

All extracted frames and quilt composites are kept in memory (a few GB for a
20-video project) so you can preview the MP4 and download everything at the
end. For very large projects (50+ videos, long clips) expect high memory use —
Chrome handles several GB comfortably, but if the tab gets killed, re-run the
pipeline (it's idempotent).

## Notes

- Videos with different frame counts: the shortest length wins (a warning is logged).
- Mixed resolutions: everything is scaled to the first video's resolution.
- The quilt JSON `frames` array is a flat list of `cols × rows` paths; index 0 is the
  bottom-left tile (Looking Glass row 0 is at the bottom).
- Browser version: fps is auto-detected by playing each video once and counting
  presented frames (`requestVideoFrameCallback`); override in the settings if needed.
