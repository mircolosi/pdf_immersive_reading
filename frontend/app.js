import * as pdfjsLib from "./vendor/pdfjs/pdf.min.mjs";

const BASE = (window.__RD_BASE__ || "").replace(/\/+$/, "");

function url(relPath) {
  const clean = String(relPath).replace(/^\/+/, "");
  return BASE ? `${BASE}/${clean}` : clean;
}

pdfjsLib.GlobalWorkerOptions.workerSrc = url("static/vendor/pdfjs/pdf.worker.min.mjs");

const SVG_NS = "http://www.w3.org/2000/svg";

// ---- DOM refs ------------------------------------------------------------

const engineInfoEl = document.getElementById("rd-engine-info");
const tabPdfBtn = document.getElementById("rd-tab-pdf");
const tabTextBtn = document.getElementById("rd-tab-text");
const fileInput = document.getElementById("rd-file-input");
const extractorSelect = document.getElementById("rd-extractor");
const speedSelect = document.getElementById("rd-speed");
const themeBtn = document.getElementById("rd-theme-btn");

const prevPageBtn = document.getElementById("rd-prev-page");
const prevSentBtn = document.getElementById("rd-prev-sent");
const playPauseBtn = document.getElementById("rd-play-pause");
const nextSentBtn = document.getElementById("rd-next-sent");
const nextPageBtn = document.getElementById("rd-next-page");
const pageInput = document.getElementById("rd-page-input");
const pageTotalEl = document.getElementById("rd-page-total");

const pdfControlsEl = document.getElementById("rd-pdf-controls");
const zoomOutBtn = document.getElementById("rd-zoom-out");
const zoomSelect = document.getElementById("rd-zoom-select");
const zoomInBtn = document.getElementById("rd-zoom-in");
const followBtn = document.getElementById("rd-follow-btn");
const progressWrap = document.getElementById("rd-progress");
const progressBar = document.getElementById("rd-progress-bar");
const progressText = document.getElementById("rd-progress-text");
const warningEl = document.getElementById("rd-warning");

const pdfStage = document.getElementById("pdf-stage");
const emptyPdfCard = document.getElementById("rd-empty-pdf");
const pdfPagesEl = document.getElementById("pdf-pages");

const textStage = document.getElementById("text-stage");
const textInput = document.getElementById("rd-text-input");
const readTextBtn = document.getElementById("rd-read-text-btn");
const textPanelWrap = document.getElementById("rd-text-panel-wrap");
const dropOverlay = document.getElementById("rd-drop-overlay");

// ---- Playback & highlight state ------------------------------------------

let currentDocVersion = -1;
let currentMode = "idle";
let currentManifest = null;
let pdfDoc = null;
let latestSnapshot = null;

let zoomMode = "fit"; // "fit" | number
let currentScale = 1.0;
let followActive = true;

let lastSentId = null;
let lastGen = null;
let lastSrc = null;
let lastAction = null;
let lastActiveSentEl = null;

let paintHandle = null;
let activeGroup = null;
let paintedWords = [];
let scanFrom = 0;

window.__rdPlaybackRate = 1.0;

// pageNo -> { pageNo, width, height, sentences, el, canvas, svg, renderedScale, renderTask, visible, overlayBuilt }
const pageRecords = new Map();
let pageObserver = null;

// ---- Audio & 60fps word highlighting -------------------------------------

function clearActiveWord() {
  if (activeGroup) activeGroup.els.forEach((el) => el.classList.remove("active-word"));
  activeGroup = null;
}

function setActiveSentence(sentId) {
  if (lastActiveSentEl && lastActiveSentEl.id !== sentId) {
    lastActiveSentEl.classList.remove("active-sentence");
    lastActiveSentEl = null;
  }
  if (!sentId) return;
  const el = document.getElementById(sentId);
  if (el) {
    el.classList.add("active-sentence");
    lastActiveSentEl = el;
  }
}

function stampTimings(sentId, timings) {
  if (!sentId || !Array.isArray(timings)) return false;
  const container = document.getElementById(sentId);
  if (!container) return false;
  container.querySelectorAll(".word").forEach((el) => {
    const t = timings[Number(el.dataset.w)];
    if (!t) return;
    el.dataset.start = String(t[0]);
    el.dataset.end = String(t[1]);
  });
  return true;
}

function loadSentenceWords(sentId) {
  clearActiveWord();
  scanFrom = 0;
  paintedWords = [];
  const container = sentId ? document.getElementById(sentId) : null;
  if (!container) return;
  const byIndex = new Map();
  container.querySelectorAll(".word[data-start]").forEach((el) => {
    const idx = el.dataset.w;
    let group = byIndex.get(idx);
    if (group) {
      group.els.push(el);
      return;
    }
    group = {
      start: parseFloat(el.dataset.start),
      end: parseFloat(el.dataset.end),
      els: [el],
    };
    byIndex.set(idx, group);
  });
  paintedWords = Array.from(byIndex.values()).sort((a, b) => a.start - b.start);
}

function paintFrame() {
  paintHandle = requestAnimationFrame(paintFrame);
  if (!paintedWords.length) return;
  const audio = document.getElementById("rd-player");
  if (!audio) return;
  const ms = audio.currentTime * 1000;

  if (scanFrom > 0 && ms < paintedWords[scanFrom].start) scanFrom = 0;
  let hit = null;
  for (let i = scanFrom; i < paintedWords.length; i++) {
    const group = paintedWords[i];
    if (ms < group.start) break;
    scanFrom = i;
    if (ms < group.end) {
      hit = group;
      break;
    }
  }
  if (hit === activeGroup) return;
  clearActiveWord();
  if (hit) {
    hit.els.forEach((el) => el.classList.add("active-word"));
    activeGroup = hit;
    if (followActive && currentMode === "pdf" && hit.els[0]) {
      const stageRect = pdfStage.getBoundingClientRect();
      const r = hit.els[0].getBoundingClientRect();
      if (r.height > 0 && (r.top < stageRect.top + stageRect.height * 0.14 || r.bottom > stageRect.top + stageRect.height * 0.84)) {
        pdfStage.scrollBy({ top: r.top - (stageRect.top + stageRect.height * 0.32), behavior: "smooth" });
      }
    }
  }
}

function startPainting() {
  if (paintHandle === null) paintFrame();
}

function stopPainting() {
  if (paintHandle !== null) cancelAnimationFrame(paintHandle);
  paintHandle = null;
}

function ensurePlayer() {
  let audio = document.getElementById("rd-player");
  if (!audio) {
    audio = document.createElement("audio");
    audio.id = "rd-player";
    audio.style.display = "none";
    audio.playbackRate = window.__rdPlaybackRate;
    document.body.appendChild(audio);

    audio.addEventListener("play", startPainting);
    audio.addEventListener("pause", stopPainting);
    audio.addEventListener("ended", () => {
      stopPainting();
      clearActiveWord();

      if (latestSnapshot && latestSnapshot.next_src && latestSnapshot.next_sent_id) {
        const nextId = latestSnapshot.next_sent_id;
        const nextSrc = url(latestSnapshot.next_src);
        lastSentId = nextId;
        lastSrc = nextSrc;
        setActiveSentence(nextId);
        stampTimings(nextId, latestSnapshot.next_timings);
        loadSentenceWords(nextId);
        scrollSentenceIntoView(nextId);
        audio.src = nextSrc;
        audio.playbackRate = window.__rdPlaybackRate;
        audio.play().catch(() => {});
      }

      postJson("api/transport", { action: "ended" }).catch(() => {});
    });
  }
  return audio;
}

// ---- Markers & Auto-scroll -----------------------------------------------

let lastMarkersKey = "";

function applyMarkers(pendingIds, errorIds) {
  const key = `${(pendingIds || []).join(",")}|${(errorIds || []).join(",")}`;
  if (key === lastMarkersKey) return;
  lastMarkersKey = key;

  document.querySelectorAll(".sentence[data-pending], .sentence[data-error]").forEach((el) => {
    el.removeAttribute("data-pending");
    el.removeAttribute("data-error");
  });
  (pendingIds || []).forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.setAttribute("data-pending", "1");
  });
  (errorIds || []).forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.setAttribute("data-error", "1");
  });
}

function scrollSentenceIntoView(sentId, pageNo = null) {
  if (!followActive) return;
  if (currentMode === "text") {
    const el = sentId ? document.getElementById(sentId) : null;
    if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }
  if (currentMode !== "pdf") return;

  const sentEl = sentId ? document.getElementById(sentId) : null;
  const targetEl = sentEl || (pageNo ? pageRecords.get(pageNo)?.el : null);
  if (!targetEl) return;

  const stageRect = pdfStage.getBoundingClientRect();
  const rect = targetEl.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return;

  const topLimit = stageRect.top + stageRect.height * 0.16;
  const bottomLimit = stageRect.top + stageRect.height * 0.78;
  if (rect.top < topLimit || rect.bottom > bottomLimit) {
    const delta = rect.top - (stageRect.top + stageRect.height * 0.32);
    pdfStage.scrollBy({ top: delta, behavior: "smooth" });
  }
}

// ---- PDF Rendering & Lazy SVG Overlays -----------------------------------

function computeScale() {
  if (zoomMode !== "fit") return zoomMode;
  if (!currentManifest || !currentManifest.pages || !currentManifest.pages.length) return 1.0;
  const maxWidth = Math.max(...currentManifest.pages.map((p) => p.width || 612));
  const avail = Math.max(pdfStage.clientWidth - 48, 320);
  return Math.min(Math.max(avail / maxWidth, 0.4), 2.5);
}

function createSvgElement(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  return el;
}

function ensurePageOverlay(rec) {
  if (rec.overlayBuilt) return;
  rec.overlayBuilt = true;

  const svg = createSvgElement("svg", {
    class: "pdf-overlay",
    viewBox: `0 0 ${rec.width} ${rec.height}`,
    preserveAspectRatio: "none",
  });

  for (const s of rec.sentences) {
    const g = createSvgElement("g", {
      id: s.id,
      class: "sentence",
      "data-page": rec.pageNo,
      "data-idx": s.idx,
    });

    for (const [x0, y0, x1, y1] of s.sentence_boxes) {
      g.appendChild(
        createSvgElement("rect", {
          class: "sentence-box",
          x: x0,
          y: y0,
          width: Math.max(x1 - x0, 1),
          height: Math.max(y1 - y0, 1),
          rx: 2,
        })
      );
    }

    s.word_boxes.forEach((boxes, wIdx) => {
      for (const [x0, y0, x1, y1] of boxes) {
        g.appendChild(
          createSvgElement("rect", {
            class: "word",
            "data-w": wIdx,
            x: x0,
            y: y0,
            width: Math.max(x1 - x0, 1),
            height: Math.max(y1 - y0, 1),
            rx: 2,
          })
        );
      }
    });

    svg.appendChild(g);
  }

  rec.svg = svg;
  rec.el.appendChild(svg);

  // Sync active highlight & timings if this overlay mounted during playback
  if (latestSnapshot && latestSnapshot.page === rec.pageNo && latestSnapshot.sent_id) {
    setActiveSentence(latestSnapshot.sent_id);
    stampTimings(latestSnapshot.sent_id, latestSnapshot.timings);
    if (!paintedWords.length) loadSentenceWords(latestSnapshot.sent_id);
    lastMarkersKey = "";
    applyMarkers(latestSnapshot.pending_ids, latestSnapshot.error_ids);
  }
}

async function renderPageCanvas(rec) {
  if (!pdfDoc || !rec.visible) return;
  const targetScale = currentScale;
  if (rec.renderedScale === targetScale && rec.canvas) return;

  if (rec.renderTask) {
    try {
      rec.renderTask.cancel();
    } catch (_) {}
    rec.renderTask = null;
  }

  const pdfPage = await pdfDoc.getPage(rec.pageNo);
  if (!rec.visible || currentScale !== targetScale || !pdfDoc) return;

  const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
  const cssWidth = Math.round(rec.width * targetScale);
  const cssHeight = Math.round(rec.height * targetScale);
  const viewport = pdfPage.getViewport({ scale: targetScale * dpr });

  if (!rec.canvas) {
    rec.canvas = document.createElement("canvas");
    rec.el.prepend(rec.canvas);
  }
  rec.canvas.width = Math.ceil(viewport.width);
  rec.canvas.height = Math.ceil(viewport.height);
  rec.canvas.style.width = `${cssWidth}px`;
  rec.canvas.style.height = `${cssHeight}px`;

  const ctx = rec.canvas.getContext("2d", { alpha: false });
  const renderTask = pdfPage.render({ canvasContext: ctx, viewport });
  rec.renderTask = renderTask;
  try {
    await renderTask.promise;
    rec.renderedScale = targetScale;
  } catch (err) {
    if (err && err.name !== "RenderingCancelledException") {
      console.error("PDF render error on page", rec.pageNo, err);
    }
  } finally {
    if (rec.renderTask === renderTask) rec.renderTask = null;
  }
}

function releaseFarCanvases(centerPage) {
  for (const [pNo, rec] of pageRecords.entries()) {
    if (!rec.visible && rec.canvas && Math.abs(pNo - centerPage) > 8) {
      if (rec.renderTask) {
        try {
          rec.renderTask.cancel();
        } catch (_) {}
        rec.renderTask = null;
      }
      rec.canvas.remove();
      rec.canvas = null;
      rec.renderedScale = 0;
    }
  }
}

function updatePageSizes() {
  currentScale = computeScale();
  for (const rec of pageRecords.values()) {
    rec.el.style.width = `${Math.round(rec.width * currentScale)}px`;
    rec.el.style.height = `${Math.round(rec.height * currentScale)}px`;
    if (rec.canvas) {
      rec.canvas.style.width = `${Math.round(rec.width * currentScale)}px`;
      rec.canvas.style.height = `${Math.round(rec.height * currentScale)}px`;
    }
    if (rec.visible) {
      renderPageCanvas(rec);
    }
  }
}

function setupObserver() {
  if (pageObserver) pageObserver.disconnect();
  pageObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const pageNo = Number(entry.target.dataset.page);
        const rec = pageRecords.get(pageNo);
        if (!rec) continue;
        rec.visible = entry.isIntersecting;
        if (rec.visible) {
          ensurePageOverlay(rec);
          renderPageCanvas(rec);
        }
      }
    },
    { root: pdfStage, rootMargin: "120% 0px" }
  );
}

async function teardownPdfStage() {
  if (pageObserver) pageObserver.disconnect();
  for (const rec of pageRecords.values()) {
    if (rec.renderTask) {
      try {
        rec.renderTask.cancel();
      } catch (_) {}
      rec.renderTask = null;
    }
  }
  pageRecords.clear();
  pdfPagesEl.innerHTML = "";
  lastActiveSentEl = null;
  clearActiveWord();
  paintedWords = [];
  if (pdfDoc) {
    try {
      await pdfDoc.destroy();
    } catch (_) {}
    pdfDoc = null;
  }
  emptyPdfCard.classList.remove("hidden");
}

async function mountPdfDocument(manifest) {
  await teardownPdfStage();
  textPanelWrap.innerHTML = '<div class="text-panel"></div>';
  emptyPdfCard.classList.add("hidden");
  currentScale = computeScale();
  setupObserver();

  for (const p of manifest.pages) {
    const pageEl = document.createElement("div");
    pageEl.className = "pdf-page";
    pageEl.dataset.page = String(p.page_no);
    pageEl.style.width = `${Math.round(p.width * currentScale)}px`;
    pageEl.style.height = `${Math.round(p.height * currentScale)}px`;
    pdfPagesEl.appendChild(pageEl);

    const rec = {
      pageNo: p.page_no,
      width: p.width,
      height: p.height,
      sentences: p.sentences,
      el: pageEl,
      canvas: null,
      svg: null,
      renderedScale: 0,
      renderTask: null,
      visible: false,
      overlayBuilt: false,
    };
    pageRecords.set(p.page_no, rec);
    pageObserver.observe(pageEl);
  }

  const loadingTask = pdfjsLib.getDocument(url(`api/pdf?doc=${manifest.doc_version}`));
  let docReady = false;
  loadingTask.onProgress = ({ loaded, total }) => {
    if (docReady) return;
    const frac = total > 0 ? 0.9 + 0.08 * Math.min(loaded / total, 1) : 0.94;
    setProgress(frac, "Rendering PDF...");
  };
  try {
    pdfDoc = await loadingTask.promise;
  } finally {
    docReady = true;
    loadingTask.onProgress = null;
    setProgress(null, "");
  }

  // Render any pages currently intersecting
  for (const rec of pageRecords.values()) {
    if (rec.visible) {
      ensurePageOverlay(rec);
      renderPageCanvas(rec);
    }
  }
}

function setProgress(fraction, label) {
  if (fraction === null || fraction === undefined || !label) {
    progressWrap.classList.add("hidden");
    progressBar.style.width = "0%";
    progressText.textContent = "";
    progressWrap.removeAttribute("aria-valuenow");
    return;
  }
  const pct = Math.max(0, Math.min(100, Math.round(fraction * 100)));
  progressWrap.classList.remove("hidden");
  progressBar.style.width = `${pct}%`;
  progressText.textContent = `${label} (${pct}%)`;
  progressWrap.setAttribute("aria-valuenow", String(pct));
}

// ---- Document & State Sync -----------------------------------------------

function switchTab(mode) {
  const showText = mode === "text";
  tabPdfBtn.classList.toggle("active", !showText);
  tabTextBtn.classList.toggle("active", showText);
  pdfStage.classList.toggle("hidden", showText);
  textStage.classList.toggle("hidden", !showText);
  pdfControlsEl.classList.toggle("hidden", showText);
}

let loadingManifestPromise = null;

async function syncDocumentManifest() {
  if (loadingManifestPromise) return loadingManifestPromise;
  loadingManifestPromise = (async () => {
    const res = await fetch(url("api/document"));
    if (!res.ok) return;
    const manifest = await res.json();
    currentManifest = manifest;
    currentDocVersion = manifest.doc_version;
    currentMode = manifest.mode;
    lastMarkersKey = "";

    if (manifest.extractor && extractorSelect.value !== manifest.extractor) {
      extractorSelect.value = manifest.extractor;
    }

    if (manifest.mode === "pdf") {
      switchTab("pdf");
      await mountPdfDocument(manifest);
    } else if (manifest.mode === "text") {
      await teardownPdfStage();
      switchTab("text");
      textPanelWrap.innerHTML = manifest.text_html || '<div class="text-panel"></div>';
    } else {
      await teardownPdfStage();
      textPanelWrap.innerHTML = '<div class="text-panel"></div>';
      switchTab("pdf");
    }
  })();
  try {
    await loadingManifestPromise;
  } finally {
    loadingManifestPromise = null;
  }
}

async function applySnapshot(snap) {
  latestSnapshot = snap;

  if (snap.doc_version !== currentDocVersion) {
    await syncDocumentManifest();
  }

  pageTotalEl.textContent = String(snap.page_count || 0);
  if (document.activeElement !== pageInput) {
    pageInput.value = String(snap.page || 0);
  }

  playPauseBtn.textContent = snap.action === "play" ? "⏸" : "▶";

  if (snap.loading_status) {
    setProgress(snap.loading_progress ?? 0.3, snap.loading_status);
  } else if (!loadingManifestPromise) {
    setProgress(null, "");
  }

  if (snap.warning) {
    warningEl.textContent = snap.warning;
    warningEl.classList.remove("hidden");
  } else {
    warningEl.textContent = "";
    warningEl.classList.add("hidden");
  }

  // Ensure overlays exist for current & next pages even if scrolled away
  if (currentMode === "pdf") {
    const activeRec = pageRecords.get(snap.page);
    if (activeRec) ensurePageOverlay(activeRec);
    if (snap.next_sent_id) {
      const m = snap.next_sent_id.match(/^sent-(\d+)-/);
      if (m) {
        const nxtRec = pageRecords.get(Number(m[1]));
        if (nxtRec) ensurePageOverlay(nxtRec);
      }
    }
  }

  const audio = ensurePlayer();
  const sentId = snap.sent_id || null;
  const gen = snap.gen ?? null;
  const action = snap.action || "pause";
  const src = snap.src ? url(snap.src) : "";
  const seekMs = Number(snap.seek_ms || 0);

  setActiveSentence(sentId);
  applyMarkers(snap.pending_ids, snap.error_ids);

  if (stampTimings(sentId, snap.timings) && !paintedWords.length) {
    loadSentenceWords(sentId);
  }

  if (sentId !== lastSentId || gen !== lastGen || src !== lastSrc) {
    const sentenceChanged = sentId !== lastSentId;
    const positionChanged = sentenceChanged || gen !== lastGen;
    lastSentId = sentId;
    lastGen = gen;
    lastSrc = src;

    if (sentenceChanged) loadSentenceWords(sentId);
    if (positionChanged) scrollSentenceIntoView(sentId, snap.page);

    if (src) {
      audio.src = src;
      audio.playbackRate = window.__rdPlaybackRate;
      const applySeek = () => {
        if (seekMs > 0) audio.currentTime = seekMs / 1000;
      };
      if (audio.readyState >= 1) applySeek();
      else audio.addEventListener("loadedmetadata", applySeek, { once: true });
      if (action === "play") audio.play().catch(() => {});
    } else if (audio.paused) {
      audio.removeAttribute("src");
    }
  } else if (action !== lastAction) {
    if (action === "play" && src && audio.paused) audio.play().catch(() => {});
    if (action === "pause" && !audio.paused) audio.pause();
  }
  lastAction = action;
}

// ---- API Helpers ---------------------------------------------------------

async function postJson(path, body) {
  const res = await fetch(url(path), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`Request ${path} failed: ${res.status}`);
  return res.json();
}

function uploadPdfFile(file) {
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  form.append("extractor", extractorSelect.value || "pymupdf-layout");
  setProgress(0.05, `Uploading ${file.name}...`);

  const xhr = new XMLHttpRequest();
  xhr.open("POST", url("api/upload"));
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable && e.total > 0) {
      setProgress(0.2 * (e.loaded / e.total), `Uploading ${file.name}...`);
    }
  };
  xhr.onload = async () => {
    if (xhr.status < 200 || xhr.status >= 300) {
      setProgress(null, "");
      warningEl.textContent = `Failed to load PDF: ${xhr.responseText || xhr.status}`;
      warningEl.classList.remove("hidden");
      return;
    }
    try {
      const snap = JSON.parse(xhr.responseText);
      await syncDocumentManifest();
      await applySnapshot(snap);
    } finally {
      setProgress(null, "");
    }
  };
  xhr.onerror = () => {
    setProgress(null, "");
    warningEl.textContent = "Failed to upload PDF: network error";
    warningEl.classList.remove("hidden");
  };
  xhr.send(form);
}

// ---- Event Wiring --------------------------------------------------------

tabPdfBtn.addEventListener("click", () => switchTab("pdf"));
tabTextBtn.addEventListener("click", () => switchTab("text"));

fileInput.addEventListener("change", (e) => {
  const file = e.target.files?.[0];
  if (file) uploadPdfFile(file);
  fileInput.value = "";
});

readTextBtn.addEventListener("click", async () => {
  const text = textInput.value;
  if (!text || !text.trim()) return;
  const snap = await postJson("api/text", { text });
  await applySnapshot(snap);
});

extractorSelect.addEventListener("change", async () => {
  const snap = await postJson("api/extractor", { extractor: extractorSelect.value });
  await applySnapshot(snap);
});

speedSelect.addEventListener("change", () => {
  const rate = parseFloat(speedSelect.value) || 1.0;
  window.__rdPlaybackRate = rate;
  const audio = document.getElementById("rd-player");
  if (audio) audio.playbackRate = rate;
});

function sendTransport(action, page = null) {
  ensurePlayer();
  const payload = page !== null ? { action, page } : { action };
  return postJson("api/transport", payload).then(applySnapshot).catch(() => {});
}

playPauseBtn.addEventListener("click", () => sendTransport("toggle"));
prevSentBtn.addEventListener("click", () => sendTransport("prev_sentence"));
nextSentBtn.addEventListener("click", () => sendTransport("next_sentence"));
prevPageBtn.addEventListener("click", () => sendTransport("prev_page"));
nextPageBtn.addEventListener("click", () => sendTransport("next_page"));

pageInput.addEventListener("change", async () => {
  const page = parseInt(pageInput.value, 10);
  if (!Number.isFinite(page) || page < 1) return;
  const rec = pageRecords.get(page);
  if (rec) rec.el.scrollIntoView({ behavior: "smooth", block: "start" });
  await sendTransport("goto_page", page);
});

function stepZoom(delta) {
  const steps = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5];
  const base = zoomMode === "fit" ? currentScale : zoomMode;
  let next = base + delta;
  if (delta > 0) next = steps.find((s) => s > base + 0.05) ?? Math.min(base + 0.25, 3.0);
  else next = [...steps].reverse().find((s) => s < base - 0.05) ?? Math.max(base - 0.25, 0.4);
  zoomMode = next;
  const matchOption = Array.from(zoomSelect.options).find((o) => Math.abs(parseFloat(o.value) - next) < 0.01);
  if (matchOption) zoomSelect.value = matchOption.value;
  updatePageSizes();
}

zoomSelect.addEventListener("change", () => {
  zoomMode = zoomSelect.value === "fit" ? "fit" : parseFloat(zoomSelect.value);
  updatePageSizes();
});
zoomInBtn.addEventListener("click", () => stepZoom(0.25));
zoomOutBtn.addEventListener("click", () => stepZoom(-0.25));

followBtn.addEventListener("click", () => {
  followActive = !followActive;
  followBtn.classList.toggle("active", followActive);
  if (followActive && latestSnapshot?.sent_id) {
    scrollSentenceIntoView(latestSnapshot.sent_id, latestSnapshot.page);
  }
});

// Click-to-seek (works identically on SVG PDF overlay and Text Mode spans)
let downX = 0;
let downY = 0;
document.addEventListener("pointerdown", (e) => {
  downX = e.clientX;
  downY = e.clientY;
});

document.addEventListener("click", (e) => {
  if (Math.hypot(e.clientX - downX, e.clientY - downY) > 5) return;
  const sentEl = e.target.closest(".sentence");
  if (!sentEl) return;
  const match = sentEl.id.match(/^sent-(\d+)-(\d+)$/);
  if (!match) return;

  const wordEl = e.target.closest(".word[data-start]");
  const offsetMs = wordEl ? parseFloat(wordEl.dataset.start) : 0;
  postJson("api/seek", {
    page: parseInt(match[1], 10),
    idx: parseInt(match[2], 10),
    offset_ms: Math.round(offsetMs),
  }).catch(() => {});
});

// Scroll-synced page counter & far-canvas memory trim
let scrollRaf = null;
pdfStage.addEventListener("scroll", () => {
  if (scrollRaf) return;
  scrollRaf = requestAnimationFrame(() => {
    scrollRaf = null;
    if (currentMode !== "pdf" || !pageRecords.size) return;
    const anchor = pdfStage.getBoundingClientRect().top + 120;
    let bestPage = 1;
    let bestDist = Infinity;
    for (const rec of pageRecords.values()) {
      const r = rec.el.getBoundingClientRect();
      const dist = Math.abs(r.top - anchor);
      if (dist < bestDist) {
        bestDist = dist;
        bestPage = rec.pageNo;
      }
    }
    if (document.activeElement !== pageInput) {
      pageInput.value = String(bestPage);
    }
    releaseFarCanvases(bestPage);
  });
});

window.addEventListener("resize", () => {
  if (zoomMode === "fit" && currentMode === "pdf") {
    updatePageSizes();
  }
});

// Drag & drop PDF anywhere
let dragDepth = 0;
window.addEventListener("dragenter", (e) => {
  if (e.dataTransfer?.types?.includes("Files")) {
    dragDepth++;
    dropOverlay.classList.remove("hidden");
  }
});
window.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) dropOverlay.classList.add("hidden");
});
window.addEventListener("dragover", (e) => {
  if (e.dataTransfer?.types?.includes("Files")) e.preventDefault();
});
window.addEventListener("drop", (e) => {
  e.preventDefault();
  dragDepth = 0;
  dropOverlay.classList.add("hidden");
  const file = e.dataTransfer?.files?.[0];
  if (file && file.name.toLowerCase().endsWith(".pdf")) {
    uploadPdfFile(file);
  }
});

// Keyboard shortcuts
document.addEventListener("keydown", (e) => {
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

  if (e.code === "Space") {
    e.preventDefault();
    sendTransport("toggle");
  } else if (e.code === "ArrowLeft") {
    e.preventDefault();
    sendTransport("prev_sentence");
  } else if (e.code === "ArrowRight") {
    e.preventDefault();
    sendTransport("next_sentence");
  } else if (e.code === "PageUp") {
    e.preventDefault();
    sendTransport("prev_page");
  } else if (e.code === "PageDown") {
    e.preventDefault();
    sendTransport("next_page");
  } else if (e.key === "+" || e.key === "=") {
    stepZoom(0.25);
  } else if (e.key === "-") {
    stepZoom(-0.25);
  }
});

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  themeBtn.textContent = theme === "dark" ? "☀️" : "🌙";
}

const savedTheme = localStorage.getItem("rd-theme");
applyTheme(savedTheme || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));

themeBtn.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  localStorage.setItem("rd-theme", next);
  applyTheme(next);
});

// ---- Startup & SSE -------------------------------------------------------

async function init() {
  const infoRes = await fetch(url("api/info"));
  if (infoRes.ok) {
    const info = await infoRes.json();
    engineInfoEl.textContent = `${info.engine} · ${info.voice}`;
    extractorSelect.innerHTML = "";
    for (const name of info.extractors || []) {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      if (name === info.extractor) opt.selected = true;
      extractorSelect.appendChild(opt);
    }
  }

  await syncDocumentManifest();

  const es = new EventSource(url("api/events"));
  es.onmessage = (event) => {
    try {
      const snap = JSON.parse(event.data);
      applySnapshot(snap);
    } catch (err) {
      console.error("SSE parse error", err);
    }
  };
}

init();
