"""Optional coordinate extractor: Docling layout model + PyMuPDF character boxes."""

from models import BBox
from pdf.extractors.base import (
    ExtractedBlock,
    ExtractedLine,
    ExtractedPage,
    PDFLayoutExtractor,
    extract_rawdict_chars,
    interpolate_span_chars,
    sort_and_space_chars,
)


def _docling_label(item) -> tuple[str, int]:
    label = str(getattr(item, "label", "")).lower()
    if "title" in label or "section_header" in label:
        level = int(getattr(item, "level", 2) or 2)
        return "heading", min(max(level, 1), 6)
    if "list" in label:
        return "list_item", 0
    if "caption" in label:
        return "caption", 0
    if "table" in label:
        return "table", 0
    return "paragraph", 0


class DoclingLayoutExtractor(PDFLayoutExtractor):
    """Uses Docling for layout/reading order and maps items onto native PyMuPDF word/char boxes."""

    def extract_pages(self, pdf_path: str) -> list[ExtractedPage]:
        import pymupdf as fitz
        from docling.document_converter import DocumentConverter

        doc_result = DocumentConverter().convert(pdf_path).document

        page_chars: dict[int, tuple[float, float, list[tuple[str, BBox, int]], list[bool]]] = {}
        with fitz.open(pdf_path) as fitz_doc:
            for page_no, page in enumerate(fitz_doc, start=1):
                rect = page.rect
                raw_lines = extract_rawdict_chars(page)
                flat: list[tuple[str, BBox, int]] = []
                for l_idx, line in enumerate(raw_lines):
                    for ch, b in line:
                        if ch.strip():
                            flat.append((ch, b, l_idx))
                page_chars[page_no] = (float(rect.width), float(rect.height), flat, [False] * len(flat))

        blocks_by_page: dict[int, list[ExtractedBlock]] = {p: [] for p in page_chars}

        for item, _level in doc_result.iterate_items():
            label = str(getattr(item, "label", "")).lower()
            if self.strip_headers_footers and ("header" in label and "section" not in label or "footer" in label):
                continue
            provs = getattr(item, "prov", None) or []
            if not provs:
                continue
            block_type, heading_level = _docling_label(item)

            for prov in provs:
                page_no = int(getattr(prov, "page_no", 1))
                if page_no not in page_chars:
                    continue
                width, height, flat, used = page_chars[page_no]
                bbox_obj = prov.bbox.to_top_left_origin(height)
                rx0, ry0, rx1, ry1 = (
                    float(bbox_obj.l) - 2.0,
                    float(bbox_obj.t) - 2.0,
                    float(bbox_obj.r) + 2.0,
                    float(bbox_obj.b) + 2.0,
                )

                by_line: dict[int, list[tuple[str, BBox]]] = {}
                for idx, (ch, box, l_idx) in enumerate(flat):
                    if used[idx]:
                        continue
                    cx = (box[0] + box[2]) / 2.0
                    cy = (box[1] + box[3]) / 2.0
                    if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
                        used[idx] = True
                        by_line.setdefault(l_idx, []).append((ch, box))

                lines: list[ExtractedLine] = []
                if by_line:
                    for l_idx in sorted(by_line):
                        chars = sort_and_space_chars(by_line[l_idx])
                        if chars:
                            lines.append(ExtractedLine(chars=chars))
                else:
                    # Scanned page fallback: interpolate item.text across provenance bbox
                    text = getattr(item, "text", "") or ""
                    if text.strip():
                        chars = interpolate_span_chars(
                            [{"text": text.strip(), "bbox": [bbox_obj.l, bbox_obj.t, bbox_obj.r, bbox_obj.b]}]
                        )
                        if chars:
                            lines.append(ExtractedLine(chars=chars))

                if lines:
                    blocks_by_page[page_no].append(
                        ExtractedBlock(block_type=block_type, heading_level=heading_level, lines=lines)
                    )

        return [
            ExtractedPage(page_no=p, width=w, height=h, blocks=blocks_by_page[p])
            for p, (w, h, _, _) in sorted(page_chars.items())
        ]
