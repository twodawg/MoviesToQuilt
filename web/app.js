/* MoviesToQuilt (web) — 100% client-side Looking Glass quilt builder.
 *
 * Pipeline (mirrors server.py):
 *   1. Scan a folder for videos (mp4/mov/m4v/webm/mkv/avi), sorted by name.
 *   2. Probe each: resolution, duration, fps (playback frame count).
 *   3. Extract every frame of every video to JPG/PNG tiles (canvas seek+draw).
 *   4. For each frame index N: write a Looking Glass quilt JSON (tile 0 =
 *      bottom-left, left→right, bottom→top) and a composite grid image.
 *   5. Encode all quilt frames into one MP4 (WebCodecs + mp4-muxer,
 *      MediaRecorder webm fallback).
 *
 * Output layout:
 *   <folder>_quilt/
 *     frames/<video-stem>/frame_%05d.{jpg|png}
 *     quilts/frame_%05d.json
 *     quilt_frames/frame_%05d.png
 *     <folder>_quilt_qs{cols}x{rows}a{aspect}.mp4
 */

const VIDEO_EXTS = new Set([".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"]);

// ---------------------------------------------------------------- state ----
const state = {
  videos: [],        // {name, file, url, width, height, duration, fps, frames}
  mode: null,        // 'fsa' | 'input' | 'drop'
  rootHandle: null,  // FSA root directory handle
  folderName: null,  // display name of the source folder
  outHandle: null,   // FSA output directory handle (or null → downloads)
  outName: null,
  running: false,
  results: new Map(), // virtual path -> Blob (download mode)
};

// ---------------------------------------------------------------- helpers ---
const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function log(msg) {
  const el = $("log");
  el.textContent += msg + "\n";
  el.scrollTop = el.scrollHeight;
}

function setProgress(pct, text) {
  $("progressFill").style.width = pct + "%";
  if (text) $("statusText").textContent = text;
}

function once(el, ev, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const to = setTimeout(() => reject(new Error(`timeout waiting for ${ev}`)), timeoutMs);
    el.addEventListener(ev, () => { clearTimeout(to); resolve(); }, { once: true });
    el.addEventListener("error", () => { clearTimeout(to); reject(new Error("media error")); }, { once: true });
  });
}

function pickGrid(n) {
  // same as server.py: best (cols, rows) with cols*rows >= n, closest to square,
  // portrait-preferred.
  let best = null, bestScore = null;
  for (let cols = 1; cols <= n; cols++) {
    const rows = Math.ceil(n / cols);
    const product = cols * rows;
    const score = [product - n, Math.abs(cols - rows), cols > rows ? 1 : 0, cols];
    if (!bestScore || score < bestScore) { bestScore = score; best = [cols, rows]; }
  }
  return best;
}

// ------------------------------------------------------------- folder pick --
async function pickFolder() {
  if (window.showDirectoryPicker) {
    try {
      const handle = await window.showDirectoryPicker({ mode: "read" });
      await handle.queryPermission?.({ mode: "read" });
      state.mode = "fsa";
      state.rootHandle = handle;
      state.folderName = handle.name;
      const files = [];
      await walkHandle(handle, (f) => files.push({ name: f.name, file: f }));
      await loadVideos(files, handle.name);
      return;
    } catch (e) {
      if (e.name === "AbortError") return; // user cancelled — do nothing
      $("dzHint").textContent = "Folder picker unavailable — using file input";
    }
  }
  $("fileInput").click();
}

async function walkHandle(handle, visit) {
  for await (const entry of handle.values()) {
    if (entry.kind === "file") {
      if (VIDEO_EXTS.has("." + entry.name.split(".").pop().toLowerCase())) {
        const file = await entry.getFile();
        visit({ name: entry.name, file });
      }
    } else if (entry.kind === "directory") {
      await walkHandle(entry, visit);
    }
  }
}

// drag & drop (works in Safari/Firefox too)
const dz = $("dropzone");
dz.addEventListener("click", pickFolder);
dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag"); });
dz.addEventListener("dragleave", () => dz.classList.remove("drag"));
dz.addEventListener("drop", async (e) => {
  e.preventDefault(); dz.classList.remove("drag");
  const items = [...e.dataTransfer.items];
  const files = [];
  for (const item of items) {
    const entry = item.webkitGetAsEntry?.();
    if (!entry) continue;
    await walkEntry(entry, files, (name, file) => files.push({ name, file }));
  }
  if (files.length) await loadVideos(files, "dropped-folder");
});

async function walkEntry(entry, files, visit) {
  if (entry.isFile) {
    const file = await new Promise((r) => entry.file(r));
    if (VIDEO_EXTS.has("." + file.name.split(".").pop().toLowerCase())) visit(file.name, file);
  } else if (entry.isDirectory) {
    const reader = entry.createReader();
    // readEntries is paginated at 100 — drain it
    let batch;
    do {
      batch = await new Promise((r) => reader.readEntries(r));
      for (const e of batch) await walkEntry(e, files, visit);
    } while (batch.length);
  }
}

$("fileInput").addEventListener("change", async (e) => {
  const files = [...e.target.files];
  if (!files.length) return;
  state.mode = "input";
  const firstDir = (files[0].webkitRelativePath || "picked-folder").split("/")[0];
  state.folderName = firstDir;
  await loadVideos(files.map((f) => ({ name: f.name, file: f })), firstDir);
});

// ---------------------------------------------------------------- scanning --
async function loadVideos(rawFiles, folderName) {
  const files = rawFiles
    .filter(({ name }) => VIDEO_EXTS.has("." + name.split(".").pop().toLowerCase()))
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
  if (!files.length) {
    $("scanInfo").innerHTML = '<span class="err">No video files found (mp4/mov/m4v/webm/mkv/avi)</span>';
    return;
  }
  $("scanInfo").textContent = `Scanning ${files.length} videos…`;
  $("videoTableWrap").classList.add("hidden");
  const tbody = $("videoTable").querySelector("tbody");
  tbody.innerHTML = "";

  state.videos = [];
  for (let i = 0; i < files.length; i++) {
    const { name, file } = files[i];
    $("scanInfo").textContent = `Scanning ${i + 1}/${files.length}: ${name}`;
    const info = await probeVideo(file, name);
    state.videos.push(info);
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${i + 1}</td><td>${name}</td>
      <td>${info.width}×${info.height}</td><td>${info.fps}</td>
      <td>${info.frames}</td><td>${info.duration.toFixed(2)}s</td>`;
    tbody.appendChild(tr);
  }
  $("videoTableWrap").classList.remove("hidden");
  $("scanInfo").innerHTML =
    `<span class="ok">✓ ${files.length} videos</span> — ` +
    `common fps ${state.videos[0].fps}, min frames ${Math.min(...state.videos.map((v) => v.frames))}` +
    (new Set(state.videos.map((v) => v.width + "x" + v.height)).size > 1
      ? ' <span class="warn">· mixed resolutions (tiles use video 1 size)</span>' : "");
  $("genBtn").disabled = false;
  updateModeBadge();
}

async function probeVideo(file, name) {
  const url = URL.createObjectURL(file);
  const v = document.createElement("video");
  v.src = url; v.muted = true; v.preload = "auto"; v.playsInline = true;
  await once(v, "loadedmetadata");
  const width = v.videoWidth, height = v.videoHeight, duration = v.duration || 0;
  let fps = 30, frames = Math.max(1, Math.round(duration * 30));
  if (duration > 0 && "requestVideoFrameCallback" in HTMLVideoElement.prototype) {
    const r = await countFramesByPlayback(v);
    if (r.frames > 1) {
      fps = snapFps(r.frames / duration);
      frames = Math.max(1, Math.round(duration * fps));
    }
  }
  URL.revokeObjectURL(url);
  return { name, file, url, width, height, duration, fps, frames };
}

// Playback counting can drop a frame under load (29.75 instead of 30);
// snap to a standard rate when close, so frame counts stay stable.
const STD_FPS = [23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60];
function snapFps(raw) {
  for (const f of STD_FPS) if (Math.abs(raw - f) / f < 0.02) return f;
  return Math.round(raw * 100) / 100;
}

function countFramesByPlayback(v) {
  return new Promise((resolve) => {
    const times = new Set();
    let cb = 0, done = false;
    const finish = () => {
      if (done) return; done = true;
      v.cancelVideoFrameCallback?.(cb);
      v.onended = null; v.onerror = null;
      v.pause();
      resolve({ frames: times.size });
    };
    const onFrame = (_now, meta) => {
      times.add(Math.round(meta.mediaTime * 1000));
      cb = v.requestVideoFrameCallback(onFrame);
    };
    cb = v.requestVideoFrameCallback(onFrame);
    v.onended = finish;
    v.onerror = finish;
    v.play().catch(finish);
    setTimeout(finish, (v.duration || 30) * 1000 + 3000);
  });
}

async function detectFps() {
  if (!state.videos.length) return;
  $("detectFpsBtn").disabled = true;
  const v = state.videos[0];
  const url = URL.createObjectURL(v.file);
  const el = document.createElement("video");
  el.src = url; el.muted = true; el.playsInline = true;
  await once(el, "loadedmetadata");
  const r = await countFramesByPlayback(el);
  URL.revokeObjectURL(url);
  if (r.frames > 1 && el.duration > 0) {
    const fps = Math.round((r.frames / el.duration) * 100) / 100;
    $("fps").value = fps;
    $("scanInfo").innerHTML += ` <span class="ok">· detected ${fps} fps (${r.frames} frames)</span>`;
  }
  $("detectFpsBtn").disabled = false;
}

// -------------------------------------------------------------- output dir --
async function pickOutput() {
  if (!window.showDirectoryPicker) { $("outBadge").textContent = "File System Access not supported — downloads"; return; }
  try {
    const handle = await window.showDirectoryPicker({ mode: "readwrite" });
    state.outHandle = handle;
    state.outName = handle.name;
    $("outBadge").textContent = handle.name;
  } catch (e) {
    if (e.name !== "AbortError") state.outHandle = null;
  }
}

function updateModeBadge() {
  const fsa = state.mode === "fsa";
  $("modeBadge").innerHTML = fsa
    ? 'Mode: <span class="ok">File System Access</span> — files are written directly to disk'
    : 'Mode: <span class="warn">file input / drag-drop</span> — outputs are offered as downloads (+ ZIP)';
}

// ------------------------------------------------------------- generation ---
async function generate() {
  if (state.running || !state.videos.length) return;
  state.running = true;
  $("genBtn").disabled = true;
  $("progressWrap").classList.remove("hidden");
  $("log").textContent = "";
  $("results").classList.add("hidden");
  state.results = new Map();
  try {
    const params = readParams();
    const { videos, cols, rows, tw, th, nFrames, fps, order, fmt, quality, base } = params;
    const slots = cols * rows;
    const aspect = tw / th;

    log(`Source: ${state.folderName} — ${videos.length} videos`);
    log(`Grid: ${cols}×${rows} (${slots} slots), tile ${tw}×${th}, ${fps} fps, ${nFrames} frames, order: ${order}`);
    log(`Output: ${base}_quilt/  →  ${base}_quilt_qs${cols}x${rows}a${aspect.toFixed(4)}.mp4`);

    // prepare output dirs (FSA) or virtual map (download mode)
    const writer = makeWriter();

    // 4. Extract frames (parallel across videos, bounded concurrency) --------
    const frames = new Map(); // video index -> Blob[]
    const CONCURRENCY = Math.min(4, videos.length);
    let nextIdx = 0;
    const doneCount = new Array(videos.length).fill(0);
    const updateExtractProgress = () => {
      const total = videos.length * nFrames;
      const done = doneCount.reduce((a, b) => a + b, 0);
      setProgress(5 + (done / total) * 50, `Extracting frames ${done}/${total}`);
    };
    const extractWorker = async () => {
      for (;;) {
        const i = nextIdx++;
        if (i >= videos.length) return;
        const v = videos[i];
        log(`Extracting ${v.name} → ${tw}×${th} ${fmt.toUpperCase()}…`);
        const blobs = await extractFrames(v, nFrames, tw, th, fmt, quality, fps,
          (done) => { doneCount[i] = done; updateExtractProgress(); });
        frames.set(i, blobs);
        if (params.keepFrames) {
          const vdir = `frames/${stem(v.name)}`;
          for (let f = 0; f < blobs.length; f++) {
            await writer.write(`${vdir}/frame_${pad5(f + 1)}.${fmt}`, blobs[f]);
          }
        }
        log(`  ✓ ${v.name}: ${blobs.length} frames${params.keepFrames ? "" : " (not kept on disk)"}`);
      }
    };
    const t0 = performance.now();
    await Promise.all(Array.from({ length: CONCURRENCY }, () => extractWorker()));
    log(`⏱ extraction: ${((performance.now() - t0) / 1000).toFixed(1)}s`);
    setProgress(55, "Building quilts");

    // 5. Quilt order (same math as server.py) --------------------------------
    const idxAsc = videos.map((_, i) => i);
    const ordered = order === "asc" ? idxAsc : [...idxAsc].reverse();
    const slotVideo = Array.from({ length: slots }, (_, p) => ordered[Math.floor((p * ordered.length) / slots)]);

    // 6. Quilt JSONs + composites ---------------------------------------------
    const useWebCodecs = "VideoEncoder" in window && window.Mp4Muxer;
    const W = tw * cols, H = th * rows;
    const webmCanvases = [];
    let previewEnc = null, fullEnc = null;
    if (useWebCodecs) {
      // A lightweight H.264 preview for the <video>, and a full-res MP4 for the
      // download. Share one encoder when the two configs match (small quilts
      // that fit H.264 full-res), so we don't encode twice for no reason.
      const previewCfg = await pickPreviewConfig(W, H, fps);
      const fullCfg = await pickFullResConfig(W, H, fps);
      previewEnc = makeEncoder(previewCfg, fps);
      const same = previewCfg.codec === fullCfg.codec &&
        previewCfg.w === fullCfg.w && previewCfg.h === fullCfg.h;
      fullEnc = same ? previewEnc : makeEncoder(fullCfg, fps);
      log(`Preview:  ${previewCfg.codec} @ ${previewCfg.w}×${previewCfg.h}` +
          (previewCfg.scale < 1 ? ` (scaled from ${W}×${H})` : " (full-res)"));
      log(`Download: ${fullCfg.codec} @ ${fullCfg.w}×${fullCfg.h}` +
          (fullCfg.scale < 1 ? ` (scaled from ${W}×${H})` : " (full-res)"));
    } else {
      log("WebCodecs unavailable — falling back to MediaRecorder (webm)");
    }

    const tQuilt = performance.now();
    for (let f = 1; f <= nFrames; f++) {
      if (f % 5 === 1 || f === nFrames)
        setProgress(55 + (f / nFrames) * 30, `Building quilt frame ${f}/${nFrames}`);
      if (f % 20 === 1)
        log(`  quilt ${f}/${nFrames} (${((performance.now() - tQuilt) / 1000).toFixed(1)}s)`);
      // one decoded bitmap per slot for this frame
      const tiles = new Array(slots);
      for (let p = 0; p < slots; p++) {
        const vi = slotVideo[p];
        const blob = frames.get(vi)[f - 1];
        tiles[p] = await toBitmap(blob);
      }
      // quilt JSON: position 0 = bottom-left
      const paths = tiles.map((_, p) =>
        `${relPrefix(base, params.relPaths)}frames/${stem(videos[slotVideo[p]].name)}/frame_${pad5(f)}.${fmt}`);
      const quilt = { width: cols, height: rows, frames: [paths] };
      await writer.write(`quilts/frame_${pad5(f)}.json`, new Blob([JSON.stringify(quilt, null, 2)], { type: "application/json" }));

      // composite: image row 0 (top) = top quilt row
      const canvas = document.createElement("canvas");
      canvas.width = cols * tw; canvas.height = rows * th;
      const ctx = canvas.getContext("2d", { alpha: false });
      ctx.fillStyle = "black";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      for (let p = 0; p < slots; p++) {
        const x = (p % cols) * tw;
        const y = (rows - 1 - (p / cols | 0)) * th;
        ctx.drawImage(tiles[p], x, y, tw, th);
        tiles[p].close?.();
      }
      if (params.keepComposites) {
        // Composites are the full-res quilt as a single image — large. JPEG keeps
        // the ZIP small (PNG would be ~10x bigger); the MP4 is unaffected (it's
        // encoded from the canvas, not this blob).
        let compBlob = await canvasToBlob(canvas, "image/jpeg", 0.9);
        // Rare under heavy memory pressure: the blob's backing store can fail to
        // read later (NotReadableError). Verify it now and re-encode once if needed.
        try { await compBlob.arrayBuffer(); }
        catch { compBlob = await canvasToBlob(canvas, "image/jpeg", 0.9); }
        await writer.write(`quilt_frames/frame_${pad5(f)}.jpg`, compBlob);
      }
      // feed MP4(s): the full-res `canvas` above is the one saved as the quilt
      // PNG; each encoder downscales internally if its config is smaller.
      if (useWebCodecs) {
        previewEnc.feed(canvas, f);
        if (fullEnc !== previewEnc) fullEnc.feed(canvas, f);
        while (previewEnc.queue > 10 || (fullEnc !== previewEnc && fullEnc.queue > 10)) await sleep(2);
      } else {
        webmCanvases.push(canvas);
      }
    }
    log(`⏱ quilts+composites: ${((performance.now() - tQuilt) / 1000).toFixed(1)}s`);
    setProgress(86, "Encoding video");

    // 7. Encode MP4 / webm -----------------------------------------------------
    const mp4Name = `${base}_quilt_qs${cols}x${rows}a${aspect.toFixed(4)}` + (useWebCodecs ? ".mp4" : ".webm");
    let videoBlob, videoMime, previewBlob, previewMime, mp4W = W, mp4H = H, previewW = W, previewH = H;
    if (useWebCodecs) {
      const tFlush = performance.now();
      videoBlob = await fullEnc.finish();                 // full-res download
      previewBlob = fullEnc === previewEnc ? videoBlob : await previewEnc.finish();
      videoMime = "video/mp4"; previewMime = "video/mp4";
      mp4W = fullEnc.cfg.w; mp4H = fullEnc.cfg.h;
      previewW = previewEnc.cfg.w; previewH = previewEnc.cfg.h;
      log(`MP4 written: ${mp4Name} (${(videoBlob.size / 1e6).toFixed(1)} MB @ ${mp4W}×${mp4H}) — flush ${((performance.now() - tFlush) / 1000).toFixed(1)}s`);
    } else {
      videoBlob = await recordWebm(webmCanvases, fps, (d, t) => setProgress(86 + (d / t) * 12, `Recording ${d}/${t}`));
      videoMime = "video/webm";
      previewBlob = videoBlob; previewMime = "video/webm";
      log(`WebM written: ${mp4Name} (${(videoBlob.size / 1e6).toFixed(1)} MB)`);
    }
    await writer.write(mp4Name, videoBlob);   // full-res MP4 to disk / ZIP

    setProgress(100, "Done");
    log(`✓ Done — ${nFrames} quilts + ${mp4Name}`);
    showResults({ mp4Name, videoBlob, videoMime, previewBlob, previewMime, mp4W, mp4H, previewW, previewH, nFrames, cols, rows, tw, th, fps, base });
  } catch (err) {
    log("ERROR: " + (err.stack || err));
    $("statusText").innerHTML = `<span class="err">Error: ${err.message}</span>`;
  } finally {
    state.running = false;
    $("genBtn").disabled = false;
  }
}

function readParams() {
  const gridMode = document.querySelector('input[name=grid]:checked').value;
  let cols, rows;
  if (gridMode === "manual") {
    cols = Math.max(1, +$("cols").value);
    rows = Math.max(1, +$("rows").value);
  } else {
    [cols, rows] = pickGrid(state.videos.length);
  }
  const slots = cols * rows;
  if (slots < state.videos.length)
    throw new Error(`Grid ${cols}×${rows} = ${slots} tiles < ${state.videos.length} videos — increase grid or use Auto`);
  const scale = Math.min(1, Math.max(0.1, +$("scale").value || 1));
  const src = state.videos[0];
  const tw = Math.max(2, Math.round(src.width * scale) >> 1 << 1);
  const th = Math.max(2, Math.round(src.height * scale) >> 1 << 1);
  const fps = Math.max(1, +$("fps").value || 30);
  const nFrames = Math.min(...state.videos.map((v) => v.frames));
  const order = document.querySelector('input[name=order]:checked').value;
  const fmt = document.querySelector('input[name=tilefmt]:checked').value;
  const quality = +$("jpegq").value || 92;
  const base = (state.folderName || "quilt").replace(/[^\w.-]+/g, "_");
  return {
    videos: state.videos, cols, rows, tw, th, nFrames, fps, order, fmt, quality, base,
    keepFrames: $("keepFrames").checked,
    keepComposites: $("keepComposites").checked,
    relPaths: $("relPaths").checked,
  };
}

// -------------------------------------------------------------- extraction --
async function extractFrames(v, nFrames, tw, th, fmt, quality, fps, onProgress) {
  const url = URL.createObjectURL(v.file);
  const el = document.createElement("video");
  el.src = url; el.muted = true; el.playsInline = true; el.preload = "auto";
  await once(el, "loadedmetadata");
  await awaitFirstFrame(el); // first frame actually presented (else drawImage → black)
  const dur = isFinite(el.duration) && el.duration > 0 ? el.duration : v.duration;
  const canvas = document.createElement("canvas");
  canvas.width = tw; canvas.height = th;
  const ctx = canvas.getContext("2d", { alpha: false });
  const mime = fmt === "png" ? "image/png" : "image/jpeg";
  const q = quality / 100;
  const blobs = [];
  for (let i = 0; i < nFrames; i++) {
    await seekTo(el, Math.min(i / fps, Math.max(0, dur - 0.001)));
    ctx.drawImage(el, 0, 0, tw, th);
    blobs.push(await canvasToBlob(canvas, mime, q));
    onProgress(i + 1, nFrames);
  }
  URL.revokeObjectURL(url);
  return blobs;
}

// Wait until the video's current frame is actually presented/decodable.
// After loadedmetadata the first frame may not be ready yet — drawImage then
// captures a black frame. rVFC is the precise signal; loadeddata is the
// classic fallback; a timeout guards against never-presenting videos.
function awaitFirstFrame(el) {
  return new Promise((resolve) => {
    let done = false;
    const fin = () => { if (!done) { done = true; resolve(); } };
    if (el.readyState >= 2) return fin(); // HAVE_CURRENT_DATA
    if ("requestVideoFrameCallback" in el) el.requestVideoFrameCallback(fin);
    el.addEventListener("loadeddata", fin, { once: true });
    setTimeout(fin, 1000);
  });
}

function seekTo(v, t) {
  return new Promise((resolve) => {
    if (Math.abs(v.currentTime - t) < 0.001) return resolve();
    let settled = false;
    const done = () => { if (!settled) { settled = true; v.removeEventListener("seeked", done); resolve(); } };
    v.addEventListener("seeked", done);
    v.currentTime = t;
    setTimeout(done, 1500); // safety net for stuck seeks
  });
}

function toBitmap(blob) {
  if ("createImageBitmap" in window) return createImageBitmap(blob);
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = URL.createObjectURL(blob);
  });
}

function canvasToBlob(canvas, mime, q) {
  return new Promise((resolve) => canvas.toBlob(resolve, mime, q));
}

// ------------------------------------------------------------------ writer --
function makeWriter() {
  if (state.outHandle) {
    return {
      async write(path, blob) {
        const parts = path.split("/");
        const name = parts.pop();
        let dir = state.outHandle;
        for (const p of parts) dir = await dir.getDirectoryHandle(p, { create: true });
        const fh = await dir.getFileHandle(name, { create: true });
        const w = await fh.createWritable();
        await w.write(blob);
        await w.close();
      },
      done: async () => { },
    };
  }
  // download mode: collect bytes under virtual paths. Reading the blob eagerly
  // (while memory pressure is lower) avoids NotReadableError when the same
  // blob is read again later for the ZIP or a preview.
  return {
    async write(path, blob) { state.results.set(path, new Uint8Array(await blob.arrayBuffer())); },
    done: async () => { },
  };
}

function relPrefix(base, relPaths) {
  return relPaths ? "" : base + "_quilt/";
}

// -------------------------------------------------------------------- webm --
async function recordWebm(canvases, fps, onProgress) {
  const canvas = canvases[0];
  const stream = canvas.captureStream(0);
  const mime = ["video/webm;codecs=vp9", "video/webm;codecs=vp8", "video/webm"]
    .find((m) => MediaRecorder.isTypeSupported(m)) || "video/webm";
  const rec = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 12_000_000 });
  const chunks = [];
  rec.ondataavailable = (e) => e.data.size && chunks.push(e.data);
  const stopped = new Promise((r) => (rec.onstop = r));
  rec.start(200);
  const ctx = canvas.getContext("2d");
  const frameMs = 1000 / fps;
  for (let i = 0; i < canvases.length; i++) {
    ctx.drawImage(canvases[i], 0, 0);
    stream.requestFrame?.();
    onProgress(i + 1, canvases.length);
    await sleep(frameMs);
  }
  await sleep(frameMs + 150);
  rec.stop();
  await stopped;
  return new Blob(chunks, { type: "video/webm" });
}

// ------------------------------------------------------------------- codec --
// Two MP4s are produced:
//   * a lightweight *preview* (H.264, downscaled to fit level 5.2 when the
//     quilt is large) for the on-page <video>, and
//   * a *full-resolution* MP4 for the download link, preferring codecs that
//     stay full-res and still play in QuickTime + VLC (H.264, then HEVC, then
//     VP9). The quilt PNG composites are always full-res either way.
// H.264 caps the coded area at ~6.3 MP/frame (level 5.2); a 4×5 quilt of
// 704×1280 tiles is 18 MP, so large quilts can't be full-res H.264.
const H264_MAX_MB = 24576; // H.264 level 5.2 max coded area (16×16 macroblocks)
const H264 = "avc1.640034"; // High profile, level 5.2 (most permissive common level)
// HEVC (H.265) is the only large-res codec that plays natively in BOTH
// QuickTime and VLC. level_idc = level*30 (5.1->153, 5.2->156, 6.0->180, ...).
// A 2816x6400@30fps quilt needs level 5.2+ (its ~540M luma samples/s exceeds
// level 5.1's 534M cap), so we try 5.1..6.2 and let the real test-encode pick.
const HEVC = [
  "hvc1.1.6.L153.B0", // Main, level 5.1 (4K)
  "hvc1.1.6.L156.B0", // Main, level 5.2 (handles 2816x6400@30fps)
  "hvc1.1.6.L180.B0", // Main, level 6.0 (8K)
  "hvc1.1.6.L183.B0", // Main, level 6.1 (8K)
  "hvc1.1.6.L186.B0", // Main, level 6.2 (8K)
];
const AV1 = ["av01.0.08M.08", "av01.0.09H.08"]; // VLC + newer QuickTime
const VP9 = "vp09.00.10.08";

function familyOf(codec) {
  return codec.startsWith("avc") ? "avc"
    : codec.startsWith("hvc") || codec.startsWith("hev") ? "hevc"
    : codec.startsWith("vp") ? "vp9"
    : codec.startsWith("av") ? "av1"
    : "avc";
}

// Actually try to encode one frame (isConfigSupported can be conservative).
async function canEncode(codec, w, h, fps) {
  try {
    const c = document.createElement("canvas");
    c.width = w; c.height = h;
    const ctx = c.getContext("2d", { alpha: false });
    const g = ctx.createLinearGradient(0, 0, w, h);
    g.addColorStop(0, "#123"); g.addColorStop(1, "#f80");
    ctx.fillStyle = g; ctx.fillRect(0, 0, w, h);
    let ok = true, bytes = 0;
    const enc = new VideoEncoder({
      output: (ch) => { bytes += ch.byteLength; },
      error: () => { ok = false; },
    });
    enc.configure({ codec, width: w, height: h, framerate: fps, bitrate: Math.max(2_000_000, (w * h * fps) / 40) });
    const vf = new VideoFrame(c, { timestamp: 0, duration: 1e6 / fps });
    enc.encode(vf, { keyFrame: true });
    vf.close();
    await enc.flush();
    enc.close();
    return ok && bytes > 0;
  } catch { return false; }
}

// Downscale dimensions to fit H.264 level 5.2's coded-area limit.
function h264Downscale(W, H) {
  const mb = (w, h) => Math.ceil(w / 16) * Math.ceil(h / 16);
  const even = (x) => Math.max(2, Math.floor(x / 2) * 2);
  if (mb(W, H) <= H264_MAX_MB) return { w: W, h: H, scale: 1 };
  const s = Math.sqrt(H264_MAX_MB / mb(W, H)) * 0.98;
  let w = even(W * s), h = even(H * s);
  while (mb(w, h) > H264_MAX_MB) { w = even(w - 16); h = even(h - 16); }
  return { w, h, scale: w / W };
}

// Preview: always H.264 — the most universally playable, and small. Full-res
// when the quilt fits level 5.2, otherwise downscaled.
async function pickPreviewConfig(W, H, fps) {
  if (await canEncode(H264, W, H, fps)) return { codec: H264, family: "avc", scale: 1, w: W, h: H };
  const d = h264Downscale(W, H);
  return { codec: H264, family: "avc", scale: d.scale, w: d.w, h: d.h };
}

// Full-res download: prefer full-res codecs that play in QuickTime + VLC.
// HEVC is the top choice (the only large-res codec native to both); AV1 and
// VP9 are VLC-friendly fallbacks for browsers without a HEVC encoder.
async function pickFullResConfig(W, H, fps) {
  const cands = [
    [H264, W, H, 1],                   // 1) H.264 full-res (when the quilt fits)
    ...HEVC.map((c) => [c, W, H, 1]),  // 2) HEVC full-res (QuickTime + VLC)
    ...AV1.map((c) => [c, W, H, 1]),   // 3) AV1 full-res (VLC, newer QuickTime)
    [VP9, W, H, 1],                    // 4) VP9 full-res (VLC)
  ];
  for (const [codec, w, h, scale] of cands) {
    if (await canEncode(codec, w, h, fps)) return { codec, family: familyOf(codec), scale, w, h };
  }
  // Last resort: H.264 downscaled (not full-res, but plays everywhere).
  const d = h264Downscale(W, H);
  return { codec: H264, family: "avc", scale: d.scale, w: d.w, h: d.h };
}

// Bundle a muxer + encoder + (optional) downscale canvas behind one API.
function makeEncoder(cfg, fps) {
  const muxer = new Mp4Muxer.Muxer({
    target: new Mp4Muxer.ArrayBufferTarget(),
    video: { codec: cfg.family, width: cfg.w, height: cfg.h, frameRate: fps },
    fastStart: "in-memory",
  });
  const encoder = new VideoEncoder({
    output: (chunk, meta) => muxer.addVideoChunk(chunk, meta),
    error: (e) => log("Encoder error: " + e),
  });
  encoder.configure({
    codec: cfg.codec,
    width: cfg.w,
    height: cfg.h,
    framerate: fps,
    bitrate: Math.max(4_000_000, Math.round(cfg.w * cfg.h * fps / 60)),
  });
  let canvas = null;
  if (cfg.scale < 1) {
    canvas = document.createElement("canvas");
    canvas.width = cfg.w; canvas.height = cfg.h;
  }
  return {
    cfg,
    get queue() { return encoder.encodeQueueSize; },
    feed(frameCanvas, f) {
      let src = frameCanvas;
      if (canvas) {
        canvas.getContext("2d", { alpha: false }).drawImage(frameCanvas, 0, 0, cfg.w, cfg.h);
        src = canvas;
      }
      const vf = new VideoFrame(src, { timestamp: (f - 1) * 1e6 / fps, duration: 1e6 / fps });
      encoder.encode(vf, { keyFrame: f % Math.max(1, Math.round(fps / 2)) === 1 });
      vf.close();
    },
    async finish() {
      await encoder.flush();
      muxer.finalize();
      encoder.close();
      return new Blob([muxer.target.buffer], { type: "video/mp4" });
    },
  };
}

// ----------------------------------------------------------------- results --
function showResults({ mp4Name, videoBlob, videoMime, previewBlob, previewMime, mp4W, mp4H, previewW, previewH, nFrames, cols, rows, tw, th, fps, base }) {
  $("results").classList.remove("hidden");
  const preview = $("mp4Preview");
  preview.src = URL.createObjectURL(previewBlob);   // lightweight preview for the <video>
  const fullUrl = URL.createObjectURL(videoBlob);   // full-res download
  const fullRes = mp4W >= cols * tw && mp4H >= rows * th;
  $("mp4Meta").textContent =
    `Download: ${mp4W}×${mp4H}, ${fps} fps, ${nFrames} frames, ${(videoBlob.size / 1e6).toFixed(1)} MB` +
    (fullRes ? " (full-res)" : " (MP4 downscaled; quilt PNGs are full-res)") +
    (previewBlob !== videoBlob ? `  ·  on-page preview ${previewW}×${previewH}` : "");
  const links = $("resultLinks");
  links.innerHTML = "";
  const addLink = (label, href, download) => {
    const a = document.createElement("a");
    a.href = href; a.textContent = label; a.download = download || "";
    links.appendChild(a);
  };
  // Primary download = the full-res MP4 (the deliverable)
  addLink("⬇ " + mp4Name + (fullRes ? "" : " (downscaled)"), fullUrl, mp4Name);
  // If the on-page preview is a separate (smaller) file, offer it too
  if (previewBlob !== videoBlob) {
    const prevName = mp4Name.replace(/\.mp4$/, "_preview.mp4");
    addLink("⬇ " + prevName, preview.src, prevName);
  }
  if (state.outHandle) {
    const d = document.createElement("span");
    d.className = "ok";
    d.textContent = `✓ written to disk: ${state.outName}/`;
    links.appendChild(d);
  } else {
    const zipBtn = document.createElement("button");
    zipBtn.textContent = "⬇ Download all (ZIP)";
    zipBtn.style.marginTop = "2px";
    zipBtn.onclick = async () => {
      zipBtn.disabled = true; zipBtn.textContent = "Zipping…";
      const zip = new JSZip();
      const root = zip.folder(base + "_quilt");
      for (const [path, val] of state.results) root.file(path, val);
      // STORE (no re-compression): the JPG/PNG/MP4 are already compressed, so
      // DEFLATE would be slow + memory-heavy for little size gain. This is what
      // made the old ZIP feel "stuck" on large projects.
      const blob = await zip.generateAsync({
        type: "blob",
        compression: "STORE",
        onUpdate: (m) => { zipBtn.textContent = `Zipping… ${Math.round(m.percent)}%`; },
      });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = base + "_quilt.zip";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
      zipBtn.disabled = false; zipBtn.textContent = "⬇ Download all (ZIP)";
    };
    links.appendChild(zipBtn);
  }
  $("summary").innerHTML =
    `Videos: <b>${state.videos.length}</b><br>` +
    `Frames per video: <b>${nFrames}</b><br>` +
    `Quilt grid: <b>${cols}×${rows}</b> (tile ${tw}×${th})<br>` +
    `Quilt JSONs: <b>${nFrames}</b> → quilts/<br>` +
    `Composites: <b>${nFrames}</b> → quilt_frames/<br>` +
    `Video: <b>${mp4Name}</b>`;
}

// ------------------------------------------------------------------ wiring --
function gridModeChanged() {
  const manual = document.querySelector('input[name=grid]:checked').value === "manual";
  $("manualGrid").classList.toggle("hidden", !manual);
}
function updateSlots() {
  const c = +$("cols").value || 1, r = +$("rows").value || 1;
  $("gridSlots").textContent = `${c * r} tiles`;
}
$("cols").addEventListener("input", updateSlots);
$("rows").addEventListener("input", updateSlots);
document.querySelector('input[name=tilefmt][value=jpg]').addEventListener("change", () => $("jpegQWrap").style.opacity = 1);
document.querySelector('input[name=tilefmt][value=png]').addEventListener("change", () => $("jpegQWrap").style.opacity = 0.4);

function stem(name) { return name.replace(/\.[^.]+$/, ""); }
function pad5(n) { return String(n).padStart(5, "0"); }

updateModeBadge();
updateSlots();

// exposed for debugging / automated tests
window.state = state;
