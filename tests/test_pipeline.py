"""Runnable self-check suite for coordinate extraction, segmentation, cache,
controller state machine, and FastAPI endpoints.
No TTS network calls — uses a fake in-process engine. Run: uv run tests/test_pipeline.py
"""

import json
import logging
import os
import re
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pymupdf
import soundfile as sf
from fastapi.testclient import TestClient

from app import create_app
from engines.base import TTSEngine
from models import AudioResult, Sentence, WordTiming
from pdf.extractors.base import ExtractedBlock, ExtractedLine, ExtractedPage
from pdf.extractors.plain import PlainLayoutExtractor
from pdf.extractors.pymupdf_layout import PyMuPDFLayoutExtractor
from playback.cache import AudioCache
from playback.controller import PlaybackController
from text.segmenter import (
    segment_extracted_page,
    segment_text,
    split_for_synthesis,
    wrap_plain_text_words_in_html,
)

_CALIBRATION_MARKER = "riverbank"


class FakeEngine(TTSEngine):
    def __init__(self, delay_s=0.0, with_timings=False):
        self.delay_s = delay_s
        self.with_timings = with_timings
        self.calls = 0

    def synthesize(self, text, out_path):
        self.calls += 1
        time.sleep(self.delay_s)
        sr = 16000
        words = text.split()
        dur_s = max(0.05, 0.05 * len(words))
        audio = np.zeros(int(sr * dur_s), dtype="float32")
        sf.write(out_path, audio, sr)
        timings = [WordTiming(w, i * 50, (i + 1) * 50) for i, w in enumerate(words)] if self.with_timings else None
        return AudioResult(sentence_key="", audio_path=out_path, duration_ms=int(dur_s * 1000), word_timings=timings)


def make_sample_pdf(path):
    with pymupdf.open() as doc:
        for i in range(3):
            page = doc.new_page()
            page.insert_textbox(
                (72, 100, 540, 700),
                f"Sentence one on page {i + 1}. Sentence two, with a comma. Sentence three wraps up.",
                fontsize=12,
            )
        doc.save(path)


def test_text_segmentation():
    sents = segment_text("First sentence. Second sentence! Third?", page_no=1)
    assert [s.text for s in sents] == ["First sentence.", "Second sentence!", "Third?"], sents

    wrapped = "This is one long sentence that\nwraps across several\nlines before it ends. Second one."
    sents = segment_text(wrapped, page_no=1)
    assert [s.text for s in sents] == [
        "This is one long sentence that wraps across several lines before it ends.",
        "Second one.",
    ], sents

    et_al = "This was shown by Smith et al. In their groundbreaking study, results were surprising. Second sentence."
    sents = segment_text(et_al, page_no=1)
    assert [s.text for s in sents] == [
        "This was shown by Smith et al. In their groundbreaking study, results were surprising.",
        "Second sentence.",
    ], sents


def test_plain_text_literal_markup_chars_survive_intact():
    raw = "Effects were strong* and moderate** across trials, p < 0.001. See [1] for variable_name_here."
    sents = segment_text(raw, page_no=1)
    joined = " ".join(s.text for s in sents)
    assert "strong*" in joined
    assert "moderate**" in joined
    assert "[1]" in joined
    assert "variable_name_here" in joined

    wrapped_html = wrap_plain_text_words_in_html("Smith & Jones <test>")
    assert re.findall(r'class="word" data-w="(\d+)"', wrapped_html) == ["0", "1", "2", "3"]


def _chars_to_line(text: str, y0: float, start_x: float = 50.0, step: float = 6.0) -> ExtractedLine:
    chars = []
    x = start_x
    for ch in text:
        chars.append((ch, (x, y0, x + step, y0 + 12.0)))
        x += step
    return ExtractedLine(chars=chars)


def test_coordinate_segmentation_dehyphenation_and_boxes():
    line1 = _chars_to_line("1. Introduction to immer-", 80.0)
    line2 = _chars_to_line("sive well-", 100.0)
    line3 = _chars_to_line("known Smith et al. Study ends. Second!", 120.0)

    ext_page = ExtractedPage(
        page_no=1,
        width=595.0,
        height=842.0,
        blocks=[ExtractedBlock(block_type="paragraph", heading_level=0, lines=[line1, line2, line3])],
    )
    pdata = segment_extracted_page(ext_page)
    assert [s.text for s in pdata.sentences] == [
        "1. Introduction to immersive well-known Smith et al. Study ends.",
        "Second!",
    ], pdata.sentences

    s0 = pdata.sentences[0]
    tokens0 = re.findall(r"\S+", s0.text)
    assert len(s0.word_boxes) == len(tokens0), (len(s0.word_boxes), tokens0)
    assert tokens0[3] == "immersive"
    assert len(s0.word_boxes[3]) == 2, "hyphenated line-wrap word must have 2 boxes (one per line)"
    assert s0.word_boxes[3][0][1] == 80.0 and s0.word_boxes[3][1][1] == 100.0
    assert tokens0[4] == "well-known"
    assert len(s0.word_boxes[4]) == 2, "compound hyphenated wrap must retain '-' and have 2 boxes"
    assert len(s0.sentence_boxes) == 3, "sentence spans 3 visual lines"

    s1 = pdata.sentences[1]
    assert len(s1.word_boxes) == 1 and len(s1.word_boxes[0]) == 1
    assert len(s1.sentence_boxes) == 1


def test_rotated_pdf_coordinates_and_headers(tmp_dir):
    os.makedirs(tmp_dir, exist_ok=True)
    rot_pdf = os.path.join(tmp_dir, "rotated.pdf")
    with pymupdf.open() as doc:
        p = doc.new_page()
        p.insert_text((72, 100), "Rotated first sentence. Rotated second!", fontsize=12)
        p.set_rotation(90)
        doc.save(rot_pdf)

    for extractor in (PlainLayoutExtractor(), PyMuPDFLayoutExtractor()):
        pages = extractor.extract_pages(rot_pdf)
        assert len(pages) == 1
        pdata = segment_extracted_page(pages[0])
        assert round(pdata.width) == 842 and round(pdata.height) == 595, (pdata.width, pdata.height)
        joined = " ".join(s.text for s in pdata.sentences)
        assert "Rotated first sentence." in joined and "Rotated second!" in joined
        for s in pdata.sentences:
            assert len(s.word_boxes) == len(re.findall(r"\S+", s.text))
            for boxes in s.word_boxes:
                for x0, y0, x1, y1 in boxes:
                    assert 0 <= x0 < x1 <= pdata.width + 2
                    assert 0 <= y0 < y1 <= pdata.height + 2


def test_extractors_strip_headers_footers_without_dropping_sparse_body(tmp_dir):
    os.makedirs(tmp_dir, exist_ok=True)
    hf_pdf = os.path.join(tmp_dir, "hf.pdf")
    with pymupdf.open() as doc:
        for p in range(1, 4):
            page = doc.new_page()
            page.insert_text((72, 36), "Running Header", fontsize=9)
            page.insert_textbox((72, 120, 500, 600), f"42\nBody text on page {p}.", fontsize=12)
            page.insert_text((290, 810), str(p), fontsize=9)
        doc.save(hf_pdf)

    for extractor in (PlainLayoutExtractor(True), PyMuPDFLayoutExtractor(True)):
        pages = extractor.extract_pages(hf_pdf)
        assert len(pages) == 3
        for p_no, ext_page in enumerate(pages, start=1):
            pdata = segment_extracted_page(ext_page)
            joined = " ".join(s.text for s in pdata.sentences)
            assert "Running Header" not in joined, joined
            assert f"Body text on page {p_no}." in joined, joined
            assert "42" in joined, joined


def test_pymupdf_layout_multicolumn_and_scanned_ocr(tmp_dir):
    os.makedirs(tmp_dir, exist_ok=True)
    pdf_path = os.path.join(tmp_dir, "multi_ocr.pdf")
    with pymupdf.open() as doc:
        p1 = doc.new_page()
        p1.insert_textbox(
            (50, 120, 270, 450),
            "Left column sentence one.\nLeft column continues here.\n"
            "More left column text.\nLeft wraps cleanly.\nLeft keeps going.\nLeft ends here.",
            fontsize=11,
        )
        p1.insert_textbox(
            (310, 120, 540, 450),
            "Right column sentence one.\nRight column continues here.\n"
            "More right column text.\nRight wraps cleanly.\nRight keeps going.\nRight ends here.",
            fontsize=11,
        )

        with pymupdf.open() as tmp_doc:
            tp = tmp_doc.new_page()
            tp.insert_text((72, 120), "Scanned OCR sentence one. Second OCR sentence!", fontsize=18)
            pix = tp.get_pixmap(dpi=150)
        p2 = doc.new_page()
        p2.insert_image(p2.rect, pixmap=pix)
        doc.save(pdf_path)

    pages = PyMuPDFLayoutExtractor(True).extract_pages(pdf_path)
    assert len(pages) == 2

    p1_data = segment_extracted_page(pages[0])
    p1_joined = " ".join(s.text for s in p1_data.sentences)
    assert p1_joined.index("Left column") < p1_joined.index("Right column"), p1_joined

    p2_data = segment_extracted_page(pages[1])
    assert len(p2_data.sentences) >= 1, "scanned page should yield OCR sentences"
    for s in p2_data.sentences:
        assert len(s.word_boxes) == len(re.findall(r"\S+", s.text))
        assert all(len(wb) >= 1 for wb in s.word_boxes)


def test_chunking():
    assert split_for_synthesis("short", 100) == ["short"]
    chunks = split_for_synthesis("a, b, c, d, e, f, g, h, i, j", 5)
    assert len(chunks) > 1
    assert "".join(chunks).replace(" ", "") == "a,b,c,d,e,f,g,h,i,j".replace(" ", "")


def test_cache_roundtrip(tmp_dir):
    cache = AudioCache(tmp_dir, "hash1", "fake", "v1")
    sentence = Sentence(page_no=1, index_in_page=0, text="hi")
    tmp_audio = tempfile.mktemp(suffix=".mp3")
    sf.write(tmp_audio, np.zeros(1600, dtype="float32"), 16000)
    result = AudioResult(
        sentence_key="k1", audio_path=tmp_audio, duration_ms=100, word_timings=[WordTiming("hi", 0, 100)]
    )
    cache.put(sentence, result)

    fetched = cache.get(sentence)
    assert fetched is not None
    assert fetched.duration_ms == 100
    assert fetched.word_timings[0].word == "hi"
    assert os.path.exists(fetched.audio_path)


def test_cache_miss_when_sentence_text_changed(tmp_dir):
    cache = AudioCache(tmp_dir, "hash1", "fake", "v1")
    stale = Sentence(page_no=1, index_in_page=0, text="The result<sup>2</sup> was.")
    tmp_audio = tempfile.mktemp(suffix=".mp3")
    sf.write(tmp_audio, np.zeros(1600, dtype="float32"), 16000)
    cache.put(
        stale,
        AudioResult(
            sentence_key="k1",
            audio_path=tmp_audio,
            duration_ms=100,
            word_timings=[WordTiming("<sup>2</sup>", 0, 100)],
        ),
    )

    fresh = Sentence(page_no=1, index_in_page=0, text="The result2 was.")
    assert cache.get(fresh) is None
    assert cache.get(stale) is not None


def test_legacy_cache_entry_is_kept_when_its_word_timings_still_match(tmp_dir):
    cache = AudioCache(tmp_dir, "hash1", "fake", "v1")

    def write_legacy_entry(sentence, spoken_words):
        audio_path, meta_path = cache._paths(sentence)
        sf.write(audio_path, np.zeros(1600, dtype="float32"), 16000)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "sentence_key": "k1",
                    "duration_ms": 100,
                    "word_timings": [
                        {"word": w, "start_ms": i * 10, "end_ms": i * 10 + 10} for i, w in enumerate(spoken_words)
                    ],
                },
                f,
            )

    unchanged = Sentence(page_no=1, index_in_page=0, text="The result2 was.")
    write_legacy_entry(unchanged, ["The", "result2", "was."])
    assert cache.get(unchanged) is not None

    changed = Sentence(page_no=2, index_in_page=0, text="The result2 was.")
    write_legacy_entry(changed, ["The", "result", "sup", "2", "sup", "was."])
    assert cache.get(changed) is None

    no_evidence = Sentence(page_no=3, index_in_page=0, text="No timings here.")
    audio_path, meta_path = cache._paths(no_evidence)
    sf.write(audio_path, np.zeros(1600, dtype="float32"), 16000)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump({"sentence_key": "k1", "duration_ms": 100, "word_timings": None}, f)
    assert cache.get(no_evidence) is None


def test_align_timings_to_words():
    def timings(*pairs):
        return [WordTiming(word=w, start_ms=s, end_ms=s + 90) for w, s in pairs]

    text = 'He said, "it works" (mostly); we shipped it.'
    words = text.split()
    aligned = PlaybackController.align_timings_to_words(
        text,
        timings(
            ("He", 0),
            ("said", 100),
            ("it", 200),
            ("works", 300),
            ("mostly", 400),
            ("we", 500),
            ("shipped", 600),
            ("it", 700),
        ),
    )
    assert len(aligned) == len(words)
    assert aligned[0] == [0, 90]
    assert aligned[2] == [200, 290]
    assert aligned[7] == [700, 790]

    merged = PlaybackController.align_timings_to_words(
        "a well-known result", timings(("a", 0), ("well", 100), ("known", 200), ("result", 300))
    )
    assert merged == [[0, 90], [100, 290], [300, 390]]

    partial = PlaybackController.align_timings_to_words(
        "we saw 42 cases", timings(("we", 0), ("saw", 100), ("forty-two", 200), ("cases", 300))
    )
    assert partial == [[0, 90], [100, 190], None, [300, 390]]


def _cfg(tmp_dir, extractor="plain", cache_enabled=True, buffer_ahead=1, split_chars=1000):
    return {
        "cache": {"dir": tmp_dir, "enabled": cache_enabled},
        "pdf": {"strip_repeated_headers_footers": False, "extractor": extractor},
        "playback": {"buffer_ahead": buffer_ahead, "split_long_sentences_over_chars": split_chars},
    }


def test_controller_seek_bumps_generation_but_keeps_ready_audio(tmp_dir, pdf_path):
    ctrl = PlaybackController(
        _cfg(tmp_dir, buffer_ahead=2), FakeEngine(delay_s=0.05), "fake", "v1", is_local_engine=True
    )
    ctrl.load_pdf(pdf_path)
    ctrl.play()
    for _ in range(40):
        if ctrl.get_ready(1, 0):
            break
        time.sleep(0.05)
    assert ctrl.get_ready(1, 0) is not None

    ctrl.seek_to_word(1, 0, offset_ms=500)
    gen_before = ctrl._generation
    ctrl.next_page()
    assert ctrl._generation == gen_before + 1
    assert ctrl.word_seek_offset_ms(1, 0) == 0
    assert ctrl.get_ready(1, 0) is not None

    ctrl.load_pdf(pdf_path, extractor_name="pymupdf-layout")
    assert ctrl._ready == {}
    ctrl._executor.shutdown(wait=True)


def test_controller_records_synthesis_failure(tmp_dir, pdf_path):
    class BrokenEngine(FakeEngine):
        def synthesize(self, text, out_path):
            if _CALIBRATION_MARKER in text:
                return super().synthesize(text, out_path)
            raise RuntimeError("engine exploded")

    ctrl = PlaybackController(_cfg(tmp_dir, cache_enabled=False), BrokenEngine(), "fake", "v1", is_local_engine=True)
    ctrl.load_pdf(pdf_path)
    for _ in range(40):
        if ctrl.error_for(1, 0):
            break
        time.sleep(0.05)
    assert "engine exploded" in (ctrl.error_for(1, 0) or "")
    assert not ctrl.is_pending(1, 0)
    _pending, failed = ctrl.marked_sentence_ids()
    assert "sent-1-0" in failed
    ctrl._executor.shutdown(wait=True)


def test_controller_survives_dead_engine_at_startup(tmp_dir):
    class DeadEngine(TTSEngine):
        def synthesize(self, text, out_path):
            raise ConnectionError("no route to host")

    ctrl = PlaybackController(_cfg(tmp_dir, cache_enabled=False), DeadEngine(), "fake", "v1", is_local_engine=True)
    assert ctrl.rtf_warning and "not responding" in ctrl.rtf_warning
    ctrl._executor.shutdown(wait=True)


def test_controller_clears_old_extractor_cache_on_switch(tmp_dir, pdf_path):
    ctrl = PlaybackController(_cfg(tmp_dir), FakeEngine(), "fake", "v1", is_local_engine=True)
    ctrl.load_pdf(pdf_path)
    old_cache_dir = ctrl.cache.dir
    assert os.path.isdir(old_cache_dir)

    ctrl.load_pdf(pdf_path, extractor_name="pymupdf-layout")
    ctrl._executor.shutdown(wait=True)
    assert not os.path.exists(old_cache_dir)
    assert os.path.isdir(ctrl.cache.dir)
    assert ctrl.cache.dir != old_cache_dir


def test_controller_cache_hit_is_fast(tmp_dir, pdf_path):
    ctrl = PlaybackController(_cfg(tmp_dir), FakeEngine(delay_s=0.2), "fake", "v1", is_local_engine=True)
    ctrl.load_pdf(pdf_path)
    ctrl.play()
    for _ in range(40):
        if ctrl.get_ready(1, 0):
            break
        time.sleep(0.05)
    assert ctrl.get_ready(1, 0) is not None

    ctrl.seek_to_sentence(1, 0)
    start = time.monotonic()
    for _ in range(30):
        if ctrl.get_ready(1, 0):
            break
        time.sleep(0.02)
    elapsed = time.monotonic() - start
    assert elapsed < 0.2, f"cache-hit replay should be near-instant, took {elapsed}s"
    ctrl._executor.shutdown(wait=True)


def test_controller_load_text_and_mode_switch(tmp_dir, pdf_path):
    ctrl = PlaybackController(
        _cfg(tmp_dir, extractor="pymupdf-layout"), FakeEngine(), "fake", "v1", is_local_engine=True
    )
    ctrl.load_text("Hello a_b_c world. Second one here.")

    assert ctrl.pdf_path is None and ctrl.text_mode and ctrl.mode == "text"
    assert ctrl.page_count == 1
    assert len(ctrl.sentences_for(1)) == 2
    assert "a_b_c" in ctrl.render_text_panel_html()

    ctrl.load_pdf(pdf_path)
    assert ctrl.text_mode is False and ctrl.mode == "pdf" and ctrl.pdf_path == pdf_path
    manifest = ctrl.document_manifest()
    assert manifest["mode"] == "pdf" and len(manifest["pages"]) == 3
    ctrl._executor.shutdown(wait=True)


def test_controller_next_position_crosses_page_boundary(tmp_dir, pdf_path):
    ctrl = PlaybackController(_cfg(tmp_dir, cache_enabled=False), FakeEngine(), "fake", "v1", is_local_engine=True)
    ctrl.load_pdf(pdf_path)
    assert ctrl.next_position() == (1, 1)

    last_page = ctrl.page_count
    ctrl.seek_to_sentence(last_page, len(ctrl.sentences_for(last_page)) - 1)
    assert ctrl.next_position() is None

    ctrl.seek_to_sentence(1, len(ctrl.sentences_for(1)) - 1)
    assert ctrl.next_position() == (2, 0)
    ctrl._executor.shutdown(wait=True)


def test_controller_chunked_synthesis(tmp_dir):
    ctrl = PlaybackController(
        _cfg(tmp_dir, buffer_ahead=0, split_chars=15), FakeEngine(), "fake", "v1", is_local_engine=True
    )
    ctrl.load_text("First clause, second clause, third clause.")
    for _ in range(40):
        if ctrl.get_ready(1, 0):
            break
        time.sleep(0.05)
    ready = ctrl.get_ready(1, 0)
    assert ready is not None and ready.audio_path.endswith(".mp3") and os.path.exists(ready.audio_path)
    ctrl._executor.shutdown(wait=True)


def test_controller_skips_empty_pages_and_pauses_at_end(tmp_dir):
    os.makedirs(tmp_dir, exist_ok=True)
    pdf_path = os.path.join(tmp_dir, "empty_mid.pdf")
    with pymupdf.open() as doc:
        p1 = doc.new_page()
        p1.insert_textbox((72, 100, 540, 700), "Page one.", fontsize=12)
        doc.new_page()
        p3 = doc.new_page()
        p3.insert_textbox((72, 100, 540, 700), "Page three.", fontsize=12)
        doc.save(pdf_path)

    ctrl = PlaybackController(_cfg(tmp_dir, cache_enabled=False), FakeEngine(), "fake", "v1", is_local_engine=True)
    ctrl.load_pdf(pdf_path)
    ctrl.play()

    assert ctrl.next_position() == (3, 0)
    ctrl.sentence_audio_ended()
    assert (ctrl.current_page, ctrl.current_index) == (3, 0)
    assert ctrl.state == "PLAYING"

    ctrl.prev_sentence()
    assert (ctrl.current_page, ctrl.current_index) == (1, 0)

    ctrl.next_sentence()
    assert (ctrl.current_page, ctrl.current_index) == (3, 0)
    ctrl.sentence_audio_ended()
    assert ctrl.state == "PAUSED"
    ctrl._executor.shutdown(wait=True)


def test_controller_stale_doc_does_not_poison_new_doc(tmp_dir):
    entered = threading.Event()
    release = threading.Event()

    class BlockingFirstEngine(FakeEngine):
        def synthesize(self, text, out_path):
            if "First document" in text:
                entered.set()
                release.wait(timeout=5)
            return super().synthesize(text, out_path)

    ctrl = PlaybackController(_cfg(tmp_dir, buffer_ahead=0), BlockingFirstEngine(), "fake", "v1", is_local_engine=True)
    ctrl.load_text("First document.")
    assert entered.wait(timeout=2)

    ctrl.load_text("Second document.")
    release.set()
    for _ in range(40):
        if ctrl.get_ready(1, 0):
            break
        time.sleep(0.05)

    ready = ctrl.get_ready(1, 0)
    assert ready is not None
    _, meta_path = ctrl.cache._paths(ctrl.sentences_for(1)[0])
    with open(meta_path, encoding="utf-8") as f:
        assert json.load(f)["text"] == "Second document."
    ctrl._executor.shutdown(wait=True)


def test_fastapi_endpoints_and_subpath(tmp_dir, pdf_path):
    ctrl = PlaybackController(
        _cfg(tmp_dir, extractor="plain"), FakeEngine(with_timings=True), "fake", "v1", is_local_engine=True
    )
    app = create_app(ctrl, root_path="/pdf")
    client = TestClient(app)

    # Index, static ESM MIME types & subpath index
    r_index = client.get("/")
    assert r_index.status_code == 200 and 'window.__RD_BASE__ = "/pdf"' in r_index.text
    assert "__RD_BASE__/" not in r_index.text
    r_js = client.get("/static/app.js")
    assert r_js.status_code == 200 and "javascript" in r_js.headers["content-type"]
    r_mjs = client.get("/static/vendor/pdfjs/pdf.min.mjs")
    assert r_mjs.status_code == 200 and "javascript" in r_mjs.headers["content-type"]
    r_sub_info = client.get("/pdf/api/info")
    assert r_sub_info.status_code == 200 and r_sub_info.json()["extractor"] == "plain"

    seen_loading = []
    unsub = ctrl.subscribe(lambda: seen_loading.append((ctrl.loading_status, ctrl.loading_progress)))

    # Upload PDF
    with open(pdf_path, "rb") as f:
        r_up = client.post(
            "/api/upload", files={"file": ("sample.pdf", f, "application/pdf")}, data={"extractor": "plain"}
        )
    unsub()
    assert r_up.status_code == 200
    snap = r_up.json()
    assert snap["mode"] == "pdf" and snap["page_count"] == 3
    assert snap["loading_status"] == "" and snap["loading_progress"] is None
    assert any(st.startswith("Extracting") and pr == 0.2 for st, pr in seen_loading), seen_loading

    # Document manifest & raw PDF endpoint
    manifest = client.get("/api/document").json()
    assert manifest["mode"] == "pdf" and len(manifest["pages"]) == 3
    assert len(manifest["pages"][0]["sentences"][0]["word_boxes"]) > 0
    r_pdf = client.get("/api/pdf")
    assert r_pdf.status_code == 200 and r_pdf.headers["content-type"] == "application/pdf"

    # Seek & wait for audio
    r_seek = client.post("/api/seek", json={"page": 2, "idx": 1, "offset_ms": 50})
    assert r_seek.status_code == 200 and r_seek.json()["state"] == "PLAYING"
    for _ in range(40):
        if ctrl.get_ready(2, 1):
            break
        time.sleep(0.05)
    r_audio = client.get("/api/audio/2/1")
    assert r_audio.status_code == 200

    # Transport & Text Mode
    assert client.post("/api/transport", json={"action": "pause"}).json()["state"] == "PAUSED"
    r_text = client.post("/api/text", json={"text": "Hello from API. Second sentence."})
    assert r_text.status_code == 200 and r_text.json()["mode"] == "text"
    assert "Hello" in client.get("/api/document").json()["text_html"]

    ctrl._executor.shutdown(wait=True)


def run_all():
    logging.getLogger("playback.controller").setLevel(logging.CRITICAL)

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "sample.pdf")
        make_sample_pdf(pdf_path)

        test_text_segmentation()
        print("ok: text segmentation")
        test_plain_text_literal_markup_chars_survive_intact()
        print("ok: plain-text literal markup chars survive intact")
        test_coordinate_segmentation_dehyphenation_and_boxes()
        print("ok: coordinate segmentation, de-hyphenation, and word/sentence boxes")
        test_rotated_pdf_coordinates_and_headers(os.path.join(tmp_dir, "rot"))
        print("ok: rotated PDF coordinates normalized")
        test_extractors_strip_headers_footers_without_dropping_sparse_body(os.path.join(tmp_dir, "hf"))
        print("ok: header/footer stripper keeps sparse body text")
        test_pymupdf_layout_multicolumn_and_scanned_ocr(os.path.join(tmp_dir, "ocr"))
        print("ok: pymupdf-layout multi-column order and scanned OCR fallback")
        test_chunking()
        print("ok: chunking")
        test_cache_roundtrip(os.path.join(tmp_dir, "cache1"))
        print("ok: cache roundtrip")
        test_cache_miss_when_sentence_text_changed(os.path.join(tmp_dir, "cache1b"))
        print("ok: cache entry invalidated when sentence text changes")
        test_legacy_cache_entry_is_kept_when_its_word_timings_still_match(os.path.join(tmp_dir, "cache1c"))
        print("ok: legacy cache entry kept when word timings still match")
        test_align_timings_to_words()
        print("ok: timings align to word indices")
        test_controller_seek_bumps_generation_but_keeps_ready_audio(os.path.join(tmp_dir, "cache2"), pdf_path)
        print("ok: seek bumps generation but keeps ready audio")
        test_controller_records_synthesis_failure(os.path.join(tmp_dir, "cache2a"), pdf_path)
        print("ok: synthesis failure recorded and surfaced")
        test_controller_survives_dead_engine_at_startup(os.path.join(tmp_dir, "cache2d"))
        print("ok: dead engine at startup degrades to warning")
        test_controller_clears_old_extractor_cache_on_switch(os.path.join(tmp_dir, "cache4"), pdf_path)
        print("ok: switching extractor clears old cache")
        test_controller_cache_hit_is_fast(os.path.join(tmp_dir, "cache3"), pdf_path)
        print("ok: cache-hit replay is fast")
        test_controller_load_text_and_mode_switch(os.path.join(tmp_dir, "cache2f"), pdf_path)
        print("ok: text mode and PDF mode switch cleanly")
        test_controller_next_position_crosses_page_boundary(os.path.join(tmp_dir, "cache2b"), pdf_path)
        print("ok: next_position crosses page boundary, stops at document end")
        test_controller_chunked_synthesis(os.path.join(tmp_dir, "chunked"))
        print("ok: chunked synthesis produces cached mp3")
        test_controller_skips_empty_pages_and_pauses_at_end(os.path.join(tmp_dir, "empty"))
        print("ok: empty pages skipped and playback pauses at end")
        test_controller_stale_doc_does_not_poison_new_doc(os.path.join(tmp_dir, "stale"))
        print("ok: stale doc synthesis cannot poison new doc")
        test_fastapi_endpoints_and_subpath(os.path.join(tmp_dir, "api"), pdf_path)
        print("ok: FastAPI endpoints and subpath prefix middleware")

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    run_all()
