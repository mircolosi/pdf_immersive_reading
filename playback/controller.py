"""State machine + sentence queue + prefetch + SSE notifications."""

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError

from engines.base import TTSEngine
from models import AudioResult, PageData, Sentence
from pdf.extractors.registry import build_extractor, resolve_extractor_name
from playback.cache import AudioCache
from text.segmenter import (
    segment_extracted_page,
    segment_text,
    split_for_synthesis,
    wrap_plain_text_words_in_html,
)
from utils.hashing import sha256_file

logger = logging.getLogger(__name__)

_CALIBRATION_TEXT = "The quick brown fox jumps over the lazy dog near the riverbank."


def _new_temp_audio(suffix: str = ".mp3", dir: str | None = None) -> str:
    """Create a closed, exclusively-created temp path."""
    fd, path = tempfile.mkstemp(suffix=suffix, dir=dir)
    os.close(fd)
    return path


class PlaybackController:
    def __init__(self, config: dict, engine: TTSEngine, engine_name: str, voice: str, is_local_engine: bool):
        self.config = config
        self.engine = engine
        self.engine_name = engine_name
        self.voice = voice

        self.cache_root = config["cache"]["dir"]
        self.cache_enabled = config["cache"]["enabled"]
        self.strip_headers_footers = config["pdf"]["strip_repeated_headers_footers"]
        self.buffer_ahead = config["playback"]["buffer_ahead"]
        self.split_over_chars = config["playback"]["split_long_sentences_over_chars"]

        self._executor = ThreadPoolExecutor(max_workers=1 if is_local_engine else self.buffer_ahead + 1)

        self.pdf_path: str | None = None
        self.pdf_hash: str | None = None
        self.mode: str = "idle"  # "idle" | "pdf" | "text"
        self.cache: AudioCache | None = None
        self.pages: dict[int, PageData] = {}
        self.sentences_by_page: dict[int, list[Sentence]] = {}
        self._panel_html_cache: dict[int, str] = {}
        self.page_count = 0

        self.current_page = 1
        self.current_index = 0
        self.state = "IDLE"  # IDLE | LOADING | PLAYING | PAUSED
        self.loading_status: str = ""
        self.loading_progress: float | None = None

        self._generation = 0
        self._doc_version = 0
        self._state_seq = 0
        self._ready: dict[tuple[int, int], AudioResult] = {}
        self._pending: dict[tuple[int, int], int] = {}
        self._word_seek_offsets: dict[tuple[int, int], int] = {}
        self._temp_files: list[str] = []
        self._errors: dict[tuple[int, int], tuple[int, str]] = {}
        self._lock = threading.Lock()
        self._listeners: set[Callable[[], None]] = set()

        self.rtf_warning: str | None = None
        try:
            self._calibrate()
        except Exception as exc:
            logger.exception("TTS calibration failed")
            self.rtf_warning = f"{self.engine_name} is not responding ({type(exc).__name__}) — playback will fail."

        raw_extractor = config["pdf"].get("extractor") or config["pdf"].get("converter", "pymupdf-layout")
        self.extractor_name = resolve_extractor_name(raw_extractor)
        self.extractor = build_extractor(self.extractor_name, self.strip_headers_footers)
        self.extractor_warning: str | None = None

    @property
    def text_mode(self) -> bool:
        return self.mode == "text"

    # ---- pub/sub for SSE -------------------------------------------

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.add(callback)

        def unsubscribe():
            with self._lock:
                self._listeners.discard(callback)

        return unsubscribe

    def _notify(self):
        with self._lock:
            self._state_seq += 1
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb()
            except Exception:
                logger.debug("SSE listener callback failed", exc_info=True)

    # ---- setup -----------------------------------------------------

    def _calibrate(self):
        tmp = _new_temp_audio()
        start = time.monotonic()
        try:
            result = self.engine.synthesize(_CALIBRATION_TEXT, tmp)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        elapsed_ms = (time.monotonic() - start) * 1000
        rtf = elapsed_ms / result.duration_ms if result.duration_ms else 0
        if rtf > 1.0:
            self.rtf_warning = (
                f"{self.engine_name} is running slower than real-time on this machine "
                f"(RTF={rtf:.2f}) — expect occasional pauses."
            )

    def load_pdf(self, pdf_path: str, extractor_name: str | None = None):
        prev_state = self.state
        old_extractor_name = self.extractor_name
        old_extractor = self.extractor

        resolved_extractor = resolve_extractor_name(extractor_name) if extractor_name else self.extractor_name
        switched_extractor = resolved_extractor != self.extractor_name
        target_extractor = (
            build_extractor(resolved_extractor, self.strip_headers_footers) if switched_extractor else self.extractor
        )

        self.state = "LOADING"
        self.loading_status = f"Extracting layout ({resolved_extractor})..."
        self.loading_progress = 0.2
        self._notify()

        try:
            extracted_pages = target_extractor.extract_pages(pdf_path)
        except ImportError as exc:
            logger.warning("Extractor %s unavailable: %s", resolved_extractor, exc)
            self.extractor_name = old_extractor_name
            self.extractor = old_extractor
            self.extractor_warning = f"{resolved_extractor} is not installed ({exc})."
            self.loading_status = ""
            self.loading_progress = None
            self.state = prev_state if self.pages else "IDLE"
            self._notify()
            return
        except Exception:
            self.loading_status = ""
            self.loading_progress = None
            self.state = prev_state if self.pages else "IDLE"
            self._notify()
            raise

        with self._lock:
            self._doc_version += 1
            self._generation += 1

        self.mode = "pdf"
        self.pdf_path = pdf_path
        self.pdf_hash = sha256_file(pdf_path)
        self.extractor_name = resolved_extractor
        self.extractor = target_extractor
        self.extractor_warning = None

        self.cache = AudioCache(
            self.cache_root, self.pdf_hash, f"{self.engine_name}__{self.extractor_name}", self.voice
        )
        if switched_extractor:
            old_cache_dir = os.path.join(self.cache_root, self.pdf_hash, f"{self.engine_name}__{old_extractor_name}")
            shutil.rmtree(old_cache_dir, ignore_errors=True)

        pages: dict[int, PageData] = {}
        sentences_by_page: dict[int, list[Sentence]] = {}
        total_pages = max(len(extracted_pages), 1)
        for idx_p, ext_page in enumerate(extracted_pages, start=1):
            self.loading_status = f"Segmenting page {idx_p} / {total_pages}..."
            self.loading_progress = 0.5 + 0.35 * (idx_p / total_pages)
            if idx_p == 1 or idx_p == total_pages or idx_p % 5 == 0:
                self._notify()
            pdata = segment_extracted_page(ext_page)
            pages[pdata.page_no] = pdata
            sentences_by_page[pdata.page_no] = pdata.sentences

        self.pages = pages
        self.sentences_by_page = sentences_by_page
        self.page_count = len(extracted_pages)
        self.current_page = 1
        self.current_index = 0
        self.loading_status = "Preparing audio..."
        self.loading_progress = 0.9
        self._reset_queue()
        self._seed_queue()
        self.loading_status = ""
        self.loading_progress = None
        self.state = "PAUSED"
        self._notify()

    def load_text(self, text: str):
        """Same pipeline as load_pdf, minus the PDF: pasted text is one page."""
        self.state = "LOADING"
        self._notify()

        self.mode = "text"
        self.pdf_path = None
        self.pdf_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.cache = AudioCache(self.cache_root, self.pdf_hash, f"{self.engine_name}__text", self.voice)

        sents = segment_text(text, page_no=1)
        self.page_count = 1
        self.extractor_warning = None
        self.pages = {1: PageData(page_no=1, width=0.0, height=0.0, sentences=sents)}
        self.sentences_by_page = {1: sents}

        self.current_page = 1
        self.current_index = 0
        self._reset_queue()
        self._seed_queue()
        self.state = "PAUSED"
        self._notify()

    def set_extractor(self, extractor_name: str):
        resolved = resolve_extractor_name(extractor_name)
        if resolved != self.extractor_name:
            self.extractor_name = resolved
            self.extractor = build_extractor(resolved, self.strip_headers_footers)

    def reload_with_extractor(self, extractor_name: str):
        """Re-run the currently open PDF through a different layout extractor."""
        if self.pdf_path and self.mode == "pdf":
            self.load_pdf(self.pdf_path, extractor_name=extractor_name)
        else:
            self.set_extractor(extractor_name)
            self._notify()

    # ---- page / sentence helpers -----------------------------------

    def sentences_for(self, page_no: int) -> list[Sentence]:
        return self.sentences_by_page.get(page_no, [])

    def current_sentence(self) -> Sentence | None:
        sents = self.sentences_for(self.current_page)
        if 0 <= self.current_index < len(sents):
            return sents[self.current_index]
        return None

    def next_position(self) -> tuple[int, int] | None:
        """(page, index) of the sentence right after the current one, crossing page boundaries."""
        positions = self._upcoming_positions(2)
        cur = (self.current_page, self.current_index)
        if positions and positions[0] != cur:
            return positions[0]
        return positions[1] if len(positions) > 1 else None

    # ---- synthesis / prefetch --------------------------------------

    def _bump_generation(self):
        with self._lock:
            self._generation += 1
            self._word_seek_offsets.clear()
        return self._generation

    def _reset_queue(self):
        self._panel_html_cache.clear()
        with self._lock:
            self._doc_version += 1
            self._ready.clear()
            self._errors.clear()
            stale_files, self._temp_files = self._temp_files, []
        for path in stale_files:
            try:
                os.remove(path)
            except OSError:
                pass
        self._bump_generation()

    def _upcoming_positions(self, count: int) -> list[tuple[int, int]]:
        positions = []
        page, idx = self.current_page, self.current_index
        while len(positions) < count and page <= self.page_count:
            sents = self.sentences_for(page)
            if idx < len(sents):
                positions.append((page, idx))
                idx += 1
            else:
                page += 1
                idx = 0
        return positions

    def _seed_queue(self):
        generation = self._generation
        for page, idx in self._upcoming_positions(self.buffer_ahead + 1):
            self._ensure_synthesizing(page, idx, generation)

    def _ensure_synthesizing(self, page: int, idx: int, generation: int):
        key = (page, idx)
        with self._lock:
            if key in self._ready or self._pending.get(key) == generation:
                return
            failed = self._errors.get(key)
            if failed and failed[0] == generation:
                return
            self._pending[key] = generation
        self._executor.submit(self._synthesize_one, page, idx, generation)

    _ENGINE_CALL_TIMEOUT_S = 30

    def _call_engine(self, text: str, out_path: str) -> AudioResult:
        one_off = ThreadPoolExecutor(max_workers=1)
        future = one_off.submit(self.engine.synthesize, text, out_path)
        try:
            return future.result(timeout=self._ENGINE_CALL_TIMEOUT_S)
        except FutureTimeoutError:
            raise RuntimeError(
                f"{self.engine_name} synthesis exceeded {self._ENGINE_CALL_TIMEOUT_S}s — treating as failed"
            )
        finally:
            one_off.shutdown(wait=False)

    def _synthesize_one(self, page: int, idx: int, generation: int):
        key = (page, idx)
        doc_version = None
        changed = False
        try:
            with self._lock:
                if generation != self._generation:
                    return
                doc_version = self._doc_version
                cache = self.cache
                pdf_hash = self.pdf_hash
            sentences = self.sentences_for(page)
            if idx >= len(sentences):
                return
            sentence = sentences[idx]

            if self.cache_enabled and cache:
                cached = cache.get(sentence)
                if cached is not None:
                    self._store_result(key, cached, doc_version)
                    changed = True
                    return

            chunks = split_for_synthesis(sentence.text, self.split_over_chars)
            if len(chunks) == 1:
                tmp = _new_temp_audio()
                try:
                    result = self._call_engine(sentence.text, tmp)
                except Exception:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    raise
            else:
                result = self._synthesize_chunked(chunks)

            with self._lock:
                stale_doc = doc_version != self._doc_version
            if stale_doc:
                try:
                    os.remove(result.audio_path)
                except OSError:
                    pass
                return

            result.sentence_key = f"{pdf_hash}:{self.engine_name}:{self.voice}:{page}:{idx}"
            if self.cache_enabled and cache:
                result = cache.put(sentence, result)
            else:
                with self._lock:
                    self._temp_files.append(result.audio_path)
            self._store_result(key, result, doc_version)
            changed = True
        except Exception as exc:
            logger.exception("synthesis failed for page %d, sentence %d", page, idx)
            with self._lock:
                if doc_version is None or doc_version == self._doc_version:
                    self._errors[key] = (generation, f"{type(exc).__name__}: {exc}")
                    changed = True
        finally:
            with self._lock:
                if self._pending.get(key) == generation:
                    del self._pending[key]
            if changed:
                self._notify()

    def _synthesize_chunked(self, chunks: list[str], out_dir: str | None = None) -> AudioResult:
        import numpy as np
        import soundfile as sf

        pieces = []
        sample_rate = None
        for chunk in chunks:
            tmp = _new_temp_audio()
            try:
                self._call_engine(chunk, tmp)
                data, sr = sf.read(tmp)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            sample_rate = sample_rate or sr
            pieces.append(data)

        combined = np.concatenate(pieces)
        out_path = _new_temp_audio(".mp3", dir=out_dir)
        try:
            sf.write(out_path, combined, sample_rate)
        except Exception:
            try:
                os.remove(out_path)
            except OSError:
                pass
            raise
        duration_ms = int(len(combined) / sample_rate * 1000)
        return AudioResult(sentence_key="", audio_path=out_path, duration_ms=duration_ms, word_timings=None)

    def _store_result(self, key: tuple[int, int], result: AudioResult, doc_version: int | None = None):
        with self._lock:
            if doc_version is not None and doc_version != self._doc_version:
                return
            self._ready[key] = result
            self._errors.pop(key, None)

    def get_ready(self, page: int, idx: int) -> AudioResult | None:
        with self._lock:
            return self._ready.get((page, idx))

    def is_pending(self, page: int, idx: int) -> bool:
        with self._lock:
            return self._pending.get((page, idx)) == self._generation

    def error_for(self, page: int, idx: int) -> str | None:
        with self._lock:
            failed = self._errors.get((page, idx))
        return failed[1] if failed else None

    # ---- transport events ------------------------------------------

    def play(self):
        self.state = "PLAYING"
        self._seed_queue()
        self._notify()

    def pause(self):
        self.state = "PAUSED"
        self._notify()

    def sentence_audio_ended(self):
        """Auto-advance to next sentence, crossing page boundary if needed."""
        if self.next_position() is None:
            self.state = "PAUSED"
            self._notify()
            return
        self.next_sentence()

    def next_sentence(self):
        nxt = self.next_position()
        if nxt:
            self.current_page, self.current_index = nxt
        self._seed_queue()
        self._notify()

    def prev_sentence(self):
        if self.current_index > 0:
            self.current_index -= 1
        else:
            page = self.current_page - 1
            while page >= 1 and not self.sentences_for(page):
                page -= 1
            if page >= 1:
                self.current_page = page
                self.current_index = len(self.sentences_for(page)) - 1
        self._bump_generation()
        self._seed_queue()
        self._notify()

    def next_page(self):
        if self.current_page < self.page_count:
            self.current_page += 1
            self.current_index = 0
            self._bump_generation()
            self._seed_queue()
            self._notify()

    def prev_page(self):
        if self.current_page > 1:
            self.current_page -= 1
            self.current_index = 0
            self._bump_generation()
            self._seed_queue()
            self._notify()

    def goto_page(self, page_no: int):
        if 1 <= page_no <= self.page_count and page_no != self.current_page:
            self.current_page = page_no
            self.current_index = 0
            self._bump_generation()
            self._seed_queue()
            self._notify()

    def seek_to_sentence(self, page: int, idx: int):
        if page < 1 or page > self.page_count:
            return
        sents = self.sentences_for(page)
        if not sents:
            return
        idx = max(0, min(idx, len(sents) - 1))
        self.current_page = page
        self.current_index = idx
        self._bump_generation()
        self._seed_queue()
        self._notify()

    def seek_to_word(self, page: int, idx: int, offset_ms: int):
        if page < 1 or page > self.page_count or not self.sentences_for(page):
            return
        self.current_page = page
        self.current_index = max(0, min(idx, len(self.sentences_for(page)) - 1))
        self._bump_generation()
        with self._lock:
            self._word_seek_offsets[(self.current_page, self.current_index)] = max(0, int(offset_ms))
        self.state = "PLAYING"
        self._seed_queue()
        self._notify()

    def word_seek_offset_ms(self, page: int, idx: int) -> int:
        with self._lock:
            return self._word_seek_offsets.get((page, idx), 0)

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def doc_version(self) -> int:
        return self._doc_version

    # ---- timing alignment & serialization --------------------------

    @staticmethod
    def align_timings_to_words(text: str, word_timings) -> list[list[int] | None]:
        """Map a sentence's `WordTiming`s onto whitespace-delimited token indices."""
        word_ranges = [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]
        aligned: list[list[int] | None] = [None] * len(word_ranges)
        cursor = 0
        index = 0
        for w in word_timings:
            found = text.find(w.word, cursor)
            if found == -1:
                continue
            cursor = found + len(w.word)
            while index < len(word_ranges) and word_ranges[index][1] <= found:
                index += 1
            if index >= len(word_ranges):
                break
            existing = aligned[index]
            aligned[index] = [existing[0] if existing else w.start_ms, w.end_ms]
        return aligned

    def word_timings_list(self, page: int, idx: int) -> list[list[int] | None] | None:
        result = self.get_ready(page, idx)
        if not result or not result.word_timings:
            return None
        sentences = self.sentences_for(page)
        if idx >= len(sentences):
            return None
        return self.align_timings_to_words(sentences[idx].text, result.word_timings)

    def word_timings_json(self, page: int, idx: int) -> str:
        timings = self.word_timings_list(page, idx)
        return json.dumps(timings) if timings is not None else ""

    def marked_sentence_ids(self) -> tuple[list[str], list[str]]:
        """(pending, failed) sentence ids across the active document."""
        pending: list[str] = []
        failed: list[str] = []
        pages_to_scan = [self.current_page]
        nxt = self.next_position()
        if nxt and nxt[0] != self.current_page:
            pages_to_scan.append(nxt[0])

        for p in pages_to_scan:
            for s in self.sentences_for(p):
                key = (s.page_no, s.index_in_page)
                if self.get_ready(*key):
                    continue
                span_id = f"sent-{s.page_no}-{s.index_in_page}"
                if self.error_for(*key):
                    failed.append(span_id)
                elif self.is_pending(*key):
                    pending.append(span_id)
        return pending, failed

    def render_text_panel_html(self) -> str:
        """HTML word-span view for pasted Text Mode (`self.mode == 'text'`)."""
        if self.mode != "text" or self.state == "LOADING":
            return '<div class="text-panel"></div>'
        sents = self.sentences_for(1)
        if not sents:
            return '<div class="text-panel"></div>'

        cached = self._panel_html_cache.get(1)
        if cached is not None:
            return cached

        parts: list[str] = []
        prev_block_index = None
        for s in sents:
            span_id = f"sent-{s.page_no}-{s.index_in_page}"
            inner = wrap_plain_text_words_in_html(s.text)
            if prev_block_index is not None and s.block_index != prev_block_index:
                parts.append("<br/>")
            prev_block_index = s.block_index
            parts.append(f'<span id="{span_id}" class="sentence">{inner}</span>')

        html = '<div class="text-panel">' + " ".join(parts) + "</div>"
        self._panel_html_cache[1] = html
        return html

    def document_manifest(self) -> dict:
        """Full document geometry + overlay boxes (PDF mode) or HTML (Text mode)."""
        pages_payload = []
        if self.mode == "pdf":
            for _, pdata in sorted(self.pages.items()):
                pages_payload.append(
                    {
                        "page_no": pdata.page_no,
                        "width": round(pdata.width, 2),
                        "height": round(pdata.height, 2),
                        "sentences": [
                            {
                                "id": f"sent-{s.page_no}-{s.index_in_page}",
                                "idx": s.index_in_page,
                                "block_type": s.block_type,
                                "sentence_boxes": [[round(v, 1) for v in b] for b in s.sentence_boxes],
                                "word_boxes": [[[round(v, 1) for v in b] for b in wb] for wb in s.word_boxes],
                            }
                            for s in pdata.sentences
                        ],
                    }
                )
        return {
            "doc_version": self._doc_version,
            "mode": self.mode,
            "page_count": self.page_count,
            "extractor": self.extractor_name,
            "text_html": self.render_text_panel_html() if self.mode == "text" else "",
            "pages": pages_payload,
        }

    def playback_snapshot(self) -> dict:
        """Lightweight playback state pushed over SSE whenever state/prefetch changes."""
        sentence = self.current_sentence()
        with self._lock:
            seq = self._state_seq
            doc_version = self._doc_version

        if sentence is None:
            return {
                "seq": seq,
                "doc_version": doc_version,
                "mode": self.mode,
                "state": self.state,
                "action": "pause",
                "page": self.current_page,
                "page_count": self.page_count,
                "idx": self.current_index,
                "sent_id": "",
                "gen": self._generation,
                "src": "",
                "seek_ms": 0,
                "timings": None,
                "next_sent_id": "",
                "next_src": "",
                "next_timings": None,
                "pending_ids": [],
                "error_ids": [],
                "loading_status": self.loading_status,
                "loading_progress": self.loading_progress,
                "warning": " | ".join(w for w in (self.rtf_warning, self.extractor_warning) if w),
            }

        page, idx = sentence.page_no, sentence.index_in_page
        ready = self.get_ready(page, idx)
        src = f"api/audio/{page}/{idx}?doc={doc_version}" if ready else ""

        nxt = self.next_position()
        next_sent_id, next_src, next_timings = "", "", None
        if nxt and self.get_ready(*nxt):
            next_sent_id = f"sent-{nxt[0]}-{nxt[1]}"
            next_src = f"api/audio/{nxt[0]}/{nxt[1]}?doc={doc_version}"
            next_timings = self.word_timings_list(*nxt)

        pending_ids, error_ids = self.marked_sentence_ids()
        err = self.error_for(page, idx)
        warning = " | ".join(
            w
            for w in (
                self.rtf_warning,
                self.extractor_warning,
                f"Synthesis failed for this sentence — {err}" if err else None,
            )
            if w
        )

        return {
            "seq": seq,
            "doc_version": doc_version,
            "mode": self.mode,
            "state": self.state,
            "action": "play" if self.state == "PLAYING" else "pause",
            "page": page,
            "page_count": self.page_count,
            "idx": idx,
            "sent_id": f"sent-{page}-{idx}",
            "gen": self._generation,
            "src": src,
            "seek_ms": self.word_seek_offset_ms(page, idx),
            "timings": self.word_timings_list(page, idx),
            "next_sent_id": next_sent_id,
            "next_src": next_src,
            "next_timings": next_timings,
            "pending_ids": pending_ids,
            "error_ids": error_ids,
            "loading_status": self.loading_status,
            "loading_progress": self.loading_progress,
            "warning": warning,
        }
