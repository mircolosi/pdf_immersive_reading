## [Unreleased]

### Features

* replace Gradio + Markdown side-panel with a FastAPI + Mozilla `pdf.js` reader featuring live on-PDF word & sentence highlighting (`<svg viewBox>` overlay) and click-to-seek directly on the PDF
* replace Markdown converters with coordinate-aware layout extractors (`pymupdf-layout` default with GNN reading order + RapidOCR fallback, `plain`, and optional `docling`) and de-hyphenating coordinate segmentation
* add continuous multi-page vertical scrolling with lazy canvas rendering, zoom controls (`Fit Width`, `75%`–`200%`, `+`/`-`), `Follow` auto-scroll, drag-and-drop upload, keyboard shortcuts, and real-time SSE playback state updates (`/api/events`)
* keep **Text** mode as a dedicated tab for pasted plain text and prepare `PageData` for future Image mode
* add `docker-compose.yml` (`pdf-immersive-reading` service/container, `PORT=3320`, `ROOT_PATH=/pdf`, `.cache` persistence, and read-only `config.yaml` mount)
* switch `Dockerfile` to `uv sync --frozen` with a BuildKit cache mount, minimal runtime `COPY`s, `ARG EXTRAS` support, and default container port `3320`
* add `uv.lock` for reproducible dependency resolution with `uv`

### Bug Fixes

* hide Gradio's progress overlay (`show_progress="hidden"`) on playback/navigation buttons and memoize `page_label`/`warning` in `poll()` to prevent whole-page flicker between sentences
* prevent stale in-flight synthesis or errors from a previous document from poisoning a newly loaded document via `_doc_version` tracking in `PlaybackController`
* prevent `_panel_html_cache` from being poisoned when `poll()` runs during `LOADING` or on empty pages
* skip empty pages during `next_position()` / `prev_sentence()` and pause playback at the end of the document
* restrict repeated header/footer stripping in `pdf/extractor.py` to each page's first and last non-empty lines so matching text in the body is preserved
* use relative `gradio_api/file=...` asset URLs and `Object.getPrototypeOf(el)` in `frontend/highlight.js` for subpath (`GRADIO_ROOT_PATH`) compatibility
* handle cross-device (`EXDEV`) moves in `AudioCache.put()` and write chunked synthesis output as `.mp3` directly inside the cache directory
* replace regex-based inline markdown and HTML stripping with `markdown-it-py` and `html.parser.HTMLParser` (blocking unsafe HTML/links)

### Chores

* consolidate Ruff configuration (`line-length = 120`) into `pyproject.toml` and remove `ruff.toml`
* update dependencies in `pyproject.toml` (`markdown-it-py`, `anyio`, `rapidocr`, `onnxruntime`; drop `pydub`)
* remove unused `Sentence.char_start`/`char_end`, `PlaybackController.stop()`/`pages_text`, and `AudioCache.audio_path_for()`
* simplify `sha256_file` to use `hashlib.file_digest` and expand `tests/test_pipeline.py` coverage

## (2026-10-21)

## [0.2.0](https://github.com/mircolosi/pdf_immersive_reading/compare/0.1.0...0.2.0) (2026-10-21)

### Features

* add changelog ([6c61225](https://github.com/mircolosi/pdf_immersive_reading/commit/6c612257f9bf2bdd49971f08ad47a7179797aa31))
* add text reader ([83a6e3a](https://github.com/mircolosi/pdf_immersive_reading/commit/83a6e3af2979d7e92f3c639d087705c5415b36b6))
* this repo can be installed via using pyproject now ([732bd33](https://github.com/mircolosi/pdf_immersive_reading/commit/732bd33d6f0223d8541281d7535ec0712e12b19f))
* update installation process and enhance README; add run and env commands to Makefile ([e9e5cfd](https://github.com/mircolosi/pdf_immersive_reading/commit/e9e5cfdd82e838c6e87943ce17cf2b3ddec9aae5))

## 0.1.0 (2026-09-10)
