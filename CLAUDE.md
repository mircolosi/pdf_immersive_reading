# CLAUDE.md

This file provides guidance to coding agents working in this repository.

## Commands

```bash
# Setup with uv (uses uv.lock)
uv sync
uv sync --extra dev

# Optional extras (Kokoro/XTTS engines, Docling extractor)
uv sync --extra all
uv sync --extra kokoro
uv sync --extra xtts
uv sync --extra docling

# Run the app
uv run app.py              # http://127.0.0.1:3320

# Run the self-check suite (plain asserts + FastAPI TestClient, no pytest)
uv run tests/test_pipeline.py

# Lint / format (configured in pyproject.toml)
uv run ruff check .
uv run ruff format --check .

# Docker (default port 3320; pass --build-arg EXTRAS=... for optional backends)
docker build -t pdf-immersive-reading .
docker run -p 3320:3320 pdf-immersive-reading
docker compose up --build
```

Never invoke bare `python`, `python3`, or `pip` — always use `uv` (`uv run`, `uv sync`, `uv lock`) or an explicit `.venv` binary (`/app/.venv/bin/python` in `Dockerfile`).

`app.py`'s `main()` reads `HOST`/`PORT`/`ROOT_PATH` (with `GRADIO_ROOT_PATH` fallback) env vars first, falling back to `config.yaml`'s `server.host`/`server.port`.

## Architecture

Local-only FastAPI + Mozilla `pdf.js` web app (binds `127.0.0.1`, single user, no auth by design) that reads PDFs aloud sentence-by-sentence with live word/sentence highlighting projected directly onto the PDF via an `<svg viewBox>` overlay, plus a **Text** mode tab for pasted plain text.

### Two pluggable-backend systems

Both **TTS engines** (`engines/`) and **PDF layout extractors** (`pdf/extractors/`) follow the same pattern: an ABC (`TTSEngine` / `PDFLayoutExtractor`), one file per backend, heavy/optional ones deferred-import their dependency inside the method body so the app boots even when optional extras aren't installed.

- **TTS engine is config-only** (`config.yaml`, chosen once at startup in `app.py:build_engine`).
- **PDF layout extractor is a live GUI dropdown** (`#rd-extractor` -> `POST /api/extractor` -> `PlaybackController.reload_with_extractor()`). Legacy converter name `"pymupdf4llm"` is mapped via `_LEGACY_ALIASES` in `pdf/extractors/registry.py` to `"pymupdf-layout"`.

### Coordinate-preserving extraction & segmentation

1. `pdf/extractors/*` emit `ExtractedPage(page_no, width, height, blocks)` containing `ExtractedBlock` and `ExtractedLine(chars=[(ch, BBox), ...])` in **visual page coordinates** (`page.rect`, transformed by `page.rotation_matrix` so rotated/cropped pages align with `pdf.js`).
   - `pymupdf-layout` (`PyMuPDFLayoutExtractor`, default): combines `pymupdf4llm.to_json()` GNN layout ordering with native `fitz` `rawdict` character boxes, falling back to span-interpolated boxes when RapidOCR processes scanned pages, and guarding header/footer stripping so 1-box sparse pages aren't dropped.
   - `plain` (`PlainLayoutExtractor`): zero-ML `rawdict` extraction sorted in reading order, merging same-y fragmented spans and stripping repeated edge headers/footers.
   - `docling` (`DoclingLayoutExtractor`, optional extra): Docling block provenance boxes intersected with native `fitz` chars.
2. `text/segmenter.py:segment_extracted_page()` joins wrapped lines inside each layout block, de-hyphenates soft line-wrap hyphens while keeping compound prefixes (`well-known`), runs `pysbd` (protecting `et al.` and leading numbered markers like `1.`), and slices per-character coordinate metadata into:
   - `Sentence.word_boxes: list[list[BBox]]` — 1-to-1 with whitespace-delimited tokens in `Sentence.text` (matching `align_timings_to_words`). A hyphenated line-wrapped word stores 2 boxes at the same index.
   - `Sentence.sentence_boxes: list[BBox]` — merged per-line rectangles for sentence-level highlighting (Kokoro/XTTS and active-sentence backdrop).
3. `text/segmenter.py:segment_text()` handles pasted plain text in **Text** mode without markdown parsing, preserving literal `*`/`_`/`[]` characters.

### `playback/controller.py` — central state machine & SSE pub/sub

`PlaybackController` owns:
- **Producer/consumer prefetch**: `ThreadPoolExecutor` synthesizing `buffer_ahead + 1` sentences ahead (1 worker for local engines, `buffer_ahead + 1` for network-bound `edge-tts`).
- **Generation-tagged seeks**: every seek/page-turn bumps `_generation` and clears `_word_seek_offsets` without clearing `_ready` (memoized audio per `(page, idx)`). Only `_reset_queue()` (new document or extractor switch) increments `_doc_version` and clears `_ready`/`_errors`.
- **On-disk cache** (`playback/cache.py`): keyed by `pdf_hash + engine__extractor + voice`, with per-sentence `text` sidecar validation.
- **SSE notifications**: `subscribe()` / `_notify()` pushes `playback_snapshot()` over `GET /api/events` whenever playback state, position, ready audio, or synthesis errors change.

### Frontend (`frontend/` + `app.py`)

- `frontend/vendor/pdfjs/` bundles Mozilla `pdfjs-dist@4.10.38` ESM (`pdf.min.mjs` + `pdf.worker.min.mjs`) so there is **no Node/npm build step** and full offline operation.
- `app.py` configures `.mjs` and `.svg` MIME types, supports subpath deployments via `ROOT_PATH` (`_SubpathPrefixMiddleware` + `window.__RD_BASE__`), and serves `/api/document`, `/api/pdf`, `/api/audio/{page}/{idx}`, `/api/upload`, `/api/text`, `/api/extractor`, `/api/transport`, `/api/seek`, and `/api/events`.
- `frontend/app.js` renders a continuous multi-page scroll stage using `IntersectionObserver` for lazy `<canvas>` rendering, `<svg viewBox="0 0 W H">` overlays (`mix-blend-mode: multiply`), 60fps `requestAnimationFrame` word highlighting, gapless `ended` handoffs using `next_src`/`next_timings`, click-to-seek on words/sentences, zoom controls, auto-follow scrolling, and keyboard shortcuts.
