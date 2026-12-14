"""Shared data model for coordinate-aware PDF/text/image reading."""

from dataclasses import dataclass, field

# (x0, y0, x1, y1) in visual top-left PDF points (or image pixels for future image mode)
BBox = tuple[float, float, float, float]


@dataclass
class Sentence:
    page_no: int
    index_in_page: int
    text: str  # cleaned, speakable text passed to TTS
    block_type: str = "paragraph"  # "paragraph" | "heading" | "list_item" | "caption" | "table"
    heading_level: int = 0  # 1-6 for headings, unused otherwise
    block_index: int = 0  # groups sentences that came from the same layout block
    # Parallel 1-to-1 with whitespace-delimited tokens in `text`.
    # Each entry holds 1+ BBoxes (2 boxes when a word is hyphenated across a line wrap).
    word_boxes: list[list[BBox]] = field(default_factory=list)
    # Merged per-line bounding boxes covering the sentence (used for sentence-level
    # highlight in Kokoro/XTTS and active-sentence underlay in edge-tts).
    sentence_boxes: list[BBox] = field(default_factory=list)

    @property
    def key_prefix(self) -> str:
        return f"{self.page_no:04d}_{self.index_in_page:04d}"


@dataclass
class PageData:
    page_no: int
    width: float
    height: float
    sentences: list[Sentence] = field(default_factory=list)


@dataclass
class WordTiming:
    word: str
    start_ms: int
    end_ms: int


@dataclass
class AudioResult:
    sentence_key: str
    audio_path: str
    duration_ms: int
    word_timings: list[WordTiming] | None
