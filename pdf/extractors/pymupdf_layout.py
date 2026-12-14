"""Default coordinate extractor: pymupdf4llm GNN layout + RapidOCR + PyMuPDF rawdict char boxes."""

import json

from models import BBox
from pdf.extractors.base import (
    ExtractedBlock,
    ExtractedLine,
    ExtractedPage,
    PDFLayoutExtractor,
    extract_rawdict_chars,
    find_repeated_edge_lines,
    interpolate_span_chars,
    normalize_edge_line,
    sort_and_space_chars,
)

_BOXCLASS_MAP: dict[str, str] = {
    "title": "heading",
    "section-header": "heading",
    "list-item": "list_item",
    "caption": "caption",
    "table": "table",
}


def _chars_in_rect(
    native_chars: list[tuple[str, BBox, int]],
    used: list[bool],
    rect: BBox,
    pad: float = 1.5,
) -> list[tuple[str, BBox, int]]:
    rx0, ry0, rx1, ry1 = rect[0] - pad, rect[1] - pad, rect[2] + pad, rect[3] + pad
    matched: list[tuple[str, BBox, int]] = []
    for idx, (ch, box, line_idx) in enumerate(native_chars):
        if used[idx]:
            continue
        cx = (box[0] + box[2]) / 2.0
        cy = (box[1] + box[3]) / 2.0
        if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
            used[idx] = True
            matched.append((ch, box, line_idx))
    return matched


def _box_text(box: dict) -> str:
    lines = []
    for tl in box.get("textlines") or []:
        t = "".join(sp.get("text", "") for sp in tl.get("spans", [])).strip()
        if t:
            lines.append(t)
    return "\n".join(lines).strip()


class PyMuPDFLayoutExtractor(PDFLayoutExtractor):
    """Uses pymupdf4llm.to_json() for GNN reading order, header/footer class hints,
    and RapidOCR fallback on scanned pages, paired with exact PyMuPDF character boxes."""

    def extract_pages(self, pdf_path: str) -> list[ExtractedPage]:
        import pymupdf as fitz
        import pymupdf4llm

        parsed = json.loads(pymupdf4llm.to_json(pdf_path))
        json_pages = parsed.get("pages", [])

        # Pre-collect native rawdict chars per page, and compute edge lines for fallback stripping
        native_by_page: dict[int, tuple[float, float, list[list[tuple[str, BBox]]]]] = {}
        with fitz.open(pdf_path) as doc:
            for page_no, page in enumerate(doc, start=1):
                rect = page.rect
                native_by_page[page_no] = (float(rect.width), float(rect.height), extract_rawdict_chars(page))

        edge_pairs: list[tuple[str | None, str | None]] = []
        for pg in json_pages:
            boxes = [b for b in pg.get("boxes", []) if _box_text(b)]
            first_t = _box_text(boxes[0]).splitlines()[0] if boxes else None
            last_t = _box_text(boxes[-1]).splitlines()[-1] if len(boxes) > 1 else None
            edge_pairs.append((first_t, last_t))
        repeated_edges = find_repeated_edge_lines(edge_pairs) if self.strip_headers_footers else set()

        extracted_pages: list[ExtractedPage] = []
        for pg in json_pages:
            page_no = int(pg["page_number"])
            fallback_w, fallback_h, raw_lines = native_by_page.get(
                page_no, (float(pg.get("width", 612.0)), float(pg.get("height", 792.0)), [])
            )
            width = float(pg.get("width") or fallback_w)
            height = float(pg.get("height") or fallback_h)

            flat_native: list[tuple[str, BBox, int]] = []
            for line_idx, line in enumerate(raw_lines):
                for ch, box in line:
                    if ch.strip():
                        flat_native.append((ch, box, line_idx))
            used = [False] * len(flat_native)

            all_boxes = pg.get("boxes", [])
            text_boxes = [b for b in all_boxes if (b.get("textlines") or b.get("boxclass") == "table")]
            multi_box_page = len(text_boxes) > 1

            blocks: list[ExtractedBlock] = []
            for b_idx, box in enumerate(all_boxes):
                boxclass = box.get("boxclass", "text")
                bx0 = float(box.get("x0", 0.0))
                by0 = float(box.get("y0", 0.0))
                bx1 = float(box.get("x1", 0.0))
                by1 = float(box.get("y1", 0.0))

                if self.strip_headers_footers and boxclass in ("page-header", "page-footer"):
                    in_edge_band = by1 <= 0.12 * height or by0 >= 0.88 * height
                    # Guard against GNN mislabeling a sparse 1-box page's only body text as page-footer/header
                    if multi_box_page and in_edge_band:
                        continue

                if repeated_edges and b_idx in (0, len(all_boxes) - 1):
                    txt = _box_text(box)
                    edge_line = txt.splitlines()[0] if b_idx == 0 and txt else (txt.splitlines()[-1] if txt else "")
                    if edge_line and normalize_edge_line(edge_line) in repeated_edges:
                        continue

                block_type = _BOXCLASS_MAP.get(boxclass, "paragraph")
                heading_level = int(box.get("header_level") or (2 if block_type == "heading" else 0))

                extracted_lines: list[ExtractedLine] = []
                textlines = box.get("textlines") or []
                if textlines:
                    for tl in textlines:
                        tl_bbox = tl.get("bbox")
                        matched = (
                            _chars_in_rect(flat_native, used, tuple(float(v) for v in tl_bbox))
                            if tl_bbox and len(tl_bbox) == 4
                            else []
                        )
                        if matched:
                            line_ids = {l_idx for _, _, l_idx in matched}
                            if len(line_ids) == 1:
                                # Preserve native rawdict order (handles vertical/rotated lines too)
                                chars = raw_lines[next(iter(line_ids))]
                            else:
                                chars = sort_and_space_chars([(ch, b) for ch, b, _ in matched])
                        else:
                            chars = interpolate_span_chars(tl.get("spans", []))
                        if any(ch.strip() for ch, _ in chars):
                            extracted_lines.append(ExtractedLine(chars=chars))
                elif boxclass not in ("picture", "formula"):
                    # Some boxes (e.g. tables or vertical/rotated textlines) omit textlines;
                    # recover unassigned native lines inside the box bbox.
                    matched = _chars_in_rect(flat_native, used, (bx0, by0, bx1, by1), pad=2.0)
                    by_line: dict[int, list[tuple[str, BBox]]] = {}
                    for ch, b, l_idx in matched:
                        by_line.setdefault(l_idx, []).append((ch, b))
                    for l_idx in sorted(by_line):
                        chars = (
                            raw_lines[l_idx]
                            if len(by_line[l_idx]) == len([c for c in raw_lines[l_idx] if c[0].strip()])
                            else sort_and_space_chars(by_line[l_idx])
                        )
                        if chars:
                            extracted_lines.append(ExtractedLine(chars=chars))

                if extracted_lines:
                    blocks.append(
                        ExtractedBlock(block_type=block_type, heading_level=heading_level, lines=extracted_lines)
                    )

            extracted_pages.append(ExtractedPage(page_no=page_no, width=width, height=height, blocks=blocks))

        return extracted_pages
