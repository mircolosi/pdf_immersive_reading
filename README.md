<div align="center">

<img src="docs/header.svg" alt="PDF Immersive Reading" width="100%">

# PDF Immersive Reading ![Static Badge](https://img.shields.io/badge/version-0.3.0-blue)

**Read PDFs aloud, sentence by sentence, with live highlighting directly on the PDF.**

[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg?logo=python)](https://www.python.org/downloads/)
[![License: BSD-3-Clause](https://img.shields.io/badge/license-BSD--3--Clause-green.svg)](LICENSE)
[![UI: FastAPI + PDF.js](https://img.shields.io/badge/UI-FastAPI%20%2B%20PDF.js-009688.svg)](https://fastapi.tiangolo.com/)
[![Runs locally](https://img.shields.io/badge/runs-locally-lightgrey.svg)](#privacy-and-network-use)

</div>

---

A local FastAPI + Mozilla `pdf.js` app that turns a PDF into an interactive audiobook.
The PDF itself fills the viewport with continuous scrolling, and the sentence and word
currently being spoken are highlighted directly over the page via a synchronized SVG
overlay — word by word when the engine supports it. Click any word or sentence on the
PDF to jump straight there. A dedicated **Text** mode tab is also included for pasted
plain text. Nothing is uploaded except, with the default engine, the sentence text sent
to Microsoft's speech endpoint (see [Privacy and network use](#privacy-and-network-use)).

## Why this exists

Reading a dense paper is easier when you can hear it and see your exact position on the
original page without splitting your eyes between a PDF preview and a separate text
transcript. Existing "read aloud" tools either read the whole page as one blob, lose
reading order on two-column layouts, or ship as cloud services. This app keeps the
document on your machine, extracts layout-aware blocks with exact word coordinates,
splits them into real sentences, and projects 60fps audio-synced highlights straight
onto the PDF.

## Features

- **Direct on-PDF highlighting**: Live word-level highlighting (`edge-tts`) and
  sentence-level highlighting (Kokoro, XTTS, or active-sentence backdrop) rendered via a
  zoom-invariant `<svg viewBox>` overlay directly over `pdf.js` canvases.
- **Click-to-seek on the PDF**: Click any word or sentence on the page to start reading
  from that exact timestamp.
- **Continuous multi-page scrolling**: Smooth vertical scrolling across the whole
  document with lazy canvas rendering, zoom (`Fit Width`, `75%`–`200%`, `+`/`-`), and
  toggleable auto-follow (`Follow`).
- **Text mode tab**: Paste plain text directly and listen with the same word-level
  highlighting and click-to-seek controls.
- **Pluggable TTS engines**: `edge-tts` (default), Kokoro, and XTTS-v2.
- **Pluggable PDF layout extractors**: `pymupdf-layout` (default, with GNN reading
  order + RapidOCR fallback), `plain`, and `docling`, swappable live from a dropdown
  without restarting or re-uploading.
- **Prefetch pipeline + SSE push**: Synthesizes sentences ahead of playback and pushes
  state immediately over Server-Sent Events (`/api/events`) for gapless playback.
- **On-disk cache** keyed by document, engine, extractor, and voice — rewinding or
  re-opening a document you've already read is instant.
- **Playback speed** from `0.50x` to `2.00x`, applied in the browser without
  re-synthesizing.
- **Light default install**: No heavy TTS or layout models downloaded up front; optional
  backends are opt-in.

## Quick start

With [`uv`](https://docs.astral.sh/uv/) (recommended, using the included `uv.lock`):

```bash
uv sync
uv run app.py
```

Or with an explicit virtual environment:

```bash
uv venv
.venv/bin/pip install -e .   # or .venv\Scripts\pip on Windows
.venv/bin/python app.py
```

Open <http://127.0.0.1:3320>, click **Open PDF** (or drag and drop a `.pdf` anywhere in
the window), and press play.

Or pass the document on the command line to skip the file picker:

```bash
uv run app.py paper.pdf
```

Optional heavier backends are opt-in:

```bash
uv sync --extra all       # all extras at once
# or just what you need:
uv sync --extra kokoro    # tts.engine: kokoro
uv sync --extra xtts      # tts.engine: xtts
uv sync --extra docling   # extractor: docling
```

Each optional backend imports its dependency only when you actually select it, so the
app still boots normally if it isn't installed.

## Configuration

Everything lives in [`config.yaml`](config.yaml): TTS engine and voice, header/footer
stripping, default layout extractor, prefetch depth, cache location, and server host/port.

| Setting | When it takes effect |
|---|---|
| `tts.engine` / voice | Read once at startup. Changing it requires a restart — local engines load their model at boot. |
| `pdf.extractor` | Starting value of the live GUI dropdown. Switching extractors re-processes the open PDF immediately. |

`HOST`, `PORT`, and `ROOT_PATH` environment variables override `server` / subpath
defaults (useful for Docker and reverse proxies).

## TTS engines

| Engine | Runs | Highlighting | Notes |
|---|---|---|---|
| `edge-tts` | Microsoft cloud endpoint | Word-level | Default. Fast, natural, needs a network connection. |
| `kokoro` | Locally, CPU or CUDA | Sentence-level | Fully offline after a one-time model download. |
| `xtts` | Locally, CUDA recommended | Sentence-level | Highest quality of the local options, slowest on CPU. Built-in speaker only. |

## PDF layout extractors

| Extractor | Dependencies | Model | Notes |
|---|---|---|---|
| `pymupdf-layout` | light (`pymupdf4llm` + `rapidocr`) | GNN + OCR | Default. Multi-column reading order, header/footer filtering, automatic OCR on scanned pages, exact character boxes. |
| `plain` | none (`pymupdf`) | none | Fast zero-ML extraction sorted in reading order with running header/footer stripping. |
| `docling` | heavy (`docling`) | small, local | Optional layout ML model mapped onto PyMuPDF character boxes. |

## Docker

```bash
docker build -t pdf-immersive-reading .
docker run -t -p 3320:3320 pdf-immersive-reading

# with a document opened at startup — the container can only see what you mount
docker run -t -p 3320:3320 -v "$PWD":/docs:ro pdf-immersive-reading /docs/paper.pdf
```

Or with Docker Compose (binds `127.0.0.1:3320`, persists `./.cache`, mounts
`./config.yaml` read-only, and sets `ROOT_PATH=/pdf`):

```bash
docker compose up --build
```

`make docker` builds and runs the container:

```bash
make docker                    # port 3320
make docker PORT=9999          # any other port
make docker PDF=paper.pdf      # mounts the file's directory and opens it
```

Pass `--build-arg EXTRAS=kokoro` or `--build-arg EXTRAS=all` to include optional
backends.

## How it works

```
PDF ──▶ PDFLayoutExtractor ──▶ ExtractedPage (blocks, lines, char bboxes)
                                      │
                                      ▼
                            Coordinate Segmenter (pysbd + de-hyphenation)
                                      │
                                      ▼
                       PageData / Sentence (word_boxes, sentence_boxes)
                                      │
             ┌────────────────────────┴────────────────────────┐
             ▼                                                 ▼
    PlaybackController (prefetch, cache, SSE)        PDF.js Canvas + SVG viewBox
```

| Path | Contents |
|---|---|
| `app.py` | FastAPI server, SSE `/api/events`, audio/PDF static routes |
| `models.py` | `BBox`, `Sentence` (`word_boxes`, `sentence_boxes`), `PageData`, `AudioResult` |
| `engines/` | TTS backends behind a common `TTSEngine` interface |
| `pdf/extractors/` | Coordinate-preserving layout backends (`pymupdf-layout`, `plain`, `docling`) |
| `text/segmenter.py` | Block-aware de-hyphenating coordinate segmenter + plain-text segmenter |
| `playback/` | Playback state machine, prefetch pool, and on-disk cache |
| `frontend/` | Vanilla JS + vendored `pdfjs-dist` continuous scroll viewer + 60fps SVG highlighter |

## Tests

```bash
uv run tests/test_pipeline.py
```

A single runnable script using plain asserts and FastAPI `TestClient`. It substitutes a
fake in-process TTS engine, so it makes no network calls and runs in a few seconds.

## Privacy and network use

- The server binds `127.0.0.1` by default and has **no authentication** — it is designed
  for single-user local use.
- **`edge-tts`, the default engine, is not offline.** Every sentence you play is sent to
  a Microsoft cloud endpoint for synthesis. Switch to Kokoro or XTTS if your documents
  must not leave the machine.
- Kokoro, XTTS, `pymupdf-layout`, RapidOCR, and Docling run locally once installed.
- Synthesized audio and uploaded temp PDFs are written to `./.cache`.

## Limitations

- A sentence that spans a page break is read as two sentences.
- Reading position isn't restored across server restarts.
- No voice cloning — XTTS uses its built-in default speaker.

## License

[BSD 3-Clause](LICENSE).
