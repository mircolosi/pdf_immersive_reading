"""PDFLayoutExtractor ABC and shared PyMuPDF coordinate helpers."""

import re
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass

from models import BBox


@dataclass
class ExtractedLine:
    """One visual line of text with per-character bounding boxes in visual page coordinates."""

    chars: list[tuple[str, BBox]]

    @property
    def text(self) -> str:
        return "".join(ch for ch, _ in self.chars)

    @property
    def bbox(self) -> BBox | None:
        if not self.chars:
            return None
        xs0 = [b[0] for _, b in self.chars]
        ys0 = [b[1] for _, b in self.chars]
        xs1 = [b[2] for _, b in self.chars]
        ys1 = [b[3] for _, b in self.chars]
        return (min(xs0), min(ys0), max(xs1), max(ys1))


@dataclass
class ExtractedBlock:
    block_type: str  # "paragraph" | "heading" | "list_item" | "caption" | "table"
    heading_level: int
    lines: list[ExtractedLine]


@dataclass
class ExtractedPage:
    page_no: int  # 1-based
    width: float
    height: float
    blocks: list[ExtractedBlock]


def normalize_edge_line(line: str) -> str:
    """Replace digit runs with '#' so 'Page 3' and 'Page 12' normalize identically."""
    return re.sub(r"\d+", "#", line.strip())


def find_repeated_edge_lines(edge_pairs: list[tuple[str | None, str | None]]) -> set[str]:
    """Return normalized first/last line strings repeating on > half of pages (min 3 pages)."""
    n_pages = len(edge_pairs)
    if n_pages < 3:
        return set()
    counts: Counter[str] = Counter()
    for first, last in edge_pairs:
        if first:
            counts[normalize_edge_line(first)] += 1
        if last and last != first:
            counts[normalize_edge_line(last)] += 1
    threshold = n_pages / 2
    return {norm for norm, count in counts.items() if count > threshold}


def extract_rawdict_chars(page) -> list[list[tuple[str, BBox]]]:
    """Return rawdict lines for a PyMuPDF page with all character bboxes mapped
    into the page's visual coordinate space (`page.rect`, handling rotation/crop)."""
    import pymupdf as fitz

    rot = page.rotation_matrix
    rd = page.get_text("rawdict", sort=True)
    raw_lines: list[list[tuple[str, BBox]]] = []
    for block in rd.get("blocks", []):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", []):
            line_chars: list[tuple[str, BBox]] = []
            for span in line.get("spans", []):
                for ch_info in span.get("chars", []):
                    ch = ch_info.get("c", "")
                    if not ch:
                        continue
                    r = fitz.Rect(ch_info["bbox"]) * rot
                    line_chars.append((ch, (float(r.x0), float(r.y0), float(r.x1), float(r.y1))))
            if any(ch.strip() for ch, _ in line_chars):
                raw_lines.append(line_chars)
    return raw_lines


def interpolate_span_chars(spans: list[dict]) -> list[tuple[str, BBox]]:
    """Fallback for OCR or span-only textlines: interpolate character boxes across each span bbox."""
    chars: list[tuple[str, BBox]] = []
    for sp in spans:
        text = sp.get("text", "")
        bbox = sp.get("bbox")
        if not text or not bbox or len(bbox) != 4:
            continue
        sx0, sy0, sx1, sy1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
        n = len(text)
        width = max(sx1 - sx0, 0.0)
        if chars and text[0] != " " and chars[-1][0] != " ":
            prev_b = chars[-1][1]
            chars.append((" ", (prev_b[2], sy0, max(prev_b[2], sx0), sy1)))
        for idx, ch in enumerate(text):
            cx0 = sx0 + (idx / n) * width
            cx1 = sx0 + ((idx + 1) / n) * width
            chars.append((ch, (cx0, sy0, cx1, sy1)))
    return chars


def sort_and_space_chars(chars: list[tuple[str, BBox]]) -> list[tuple[str, BBox]]:
    """Sort characters left-to-right on a visual line and insert spaces across horizontal word gaps."""
    non_space = [(ch, b) for ch, b in chars if ch.strip()]
    if not non_space:
        return []
    non_space.sort(key=lambda item: (item[1][0], item[1][2]))
    heights = [max(b[3] - b[1], 1.0) for _, b in non_space]
    median_h = sorted(heights)[len(heights) // 2]
    gap_threshold = max(1.5, 0.22 * median_h)

    spaced: list[tuple[str, BBox]] = []
    for idx, (ch, box) in enumerate(non_space):
        if idx > 0:
            prev_box = non_space[idx - 1][1]
            if box[0] - prev_box[2] > gap_threshold:
                spaced.append((" ", (prev_box[2], min(prev_box[1], box[1]), box[0], max(prev_box[3], box[3]))))
        spaced.append((ch, box))
    return spaced


class PDFLayoutExtractor(ABC):
    """Pluggable PDF -> structured layout + word-coordinate backend."""

    supports_pages: bool = True

    def __init__(self, strip_headers_footers: bool = True):
        self.strip_headers_footers = strip_headers_footers

    @abstractmethod
    def extract_pages(self, pdf_path: str) -> list[ExtractedPage]:
        """Extract ordered layout blocks and character coordinates for each 1-based page."""
