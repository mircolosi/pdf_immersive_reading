"""Baseline coordinate extractor: raw PyMuPDF blocks & lines, zero ML dependencies."""

from pdf.extractors.base import (
    ExtractedBlock,
    ExtractedLine,
    ExtractedPage,
    PDFLayoutExtractor,
    find_repeated_edge_lines,
    normalize_edge_line,
)


def _merge_same_y_lines(raw_lines: list[list[tuple[str, tuple[float, float, float, float]]]]) -> list[ExtractedLine]:
    """Merge PyMuPDF lines that share the same visual baseline (e.g. tabbed columns/words on one row)."""
    if not raw_lines:
        return []
    merged: list[list[tuple[str, tuple[float, float, float, float]]]] = [list(raw_lines[0])]
    for chars in raw_lines[1:]:
        prev = merged[-1]
        prev_non = [b for ch, b in prev if ch.strip()]
        cur_non = [b for ch, b in chars if ch.strip()]
        if prev_non and cur_non:
            py_mid = (min(b[1] for b in prev_non) + max(b[3] for b in prev_non)) / 2
            cy_mid = (min(b[1] for b in cur_non) + max(b[3] for b in cur_non)) / 2
            min_h = min(
                max(b[3] - b[1] for b in prev_non),
                max(b[3] - b[1] for b in cur_non),
            )
            px1 = max(b[2] for b in prev_non)
            cx0 = min(b[0] for b in cur_non)
            if abs(py_mid - cy_mid) < 0.45 * max(min_h, 4.0) and cx0 >= px1 - 2.0:
                gap_box = (px1, min(b[1] for b in cur_non), max(px1, cx0), max(b[3] for b in cur_non))
                prev.append((" ", gap_box))
                prev.extend(chars)
                continue
        merged.append(list(chars))
    return [ExtractedLine(chars=chars) for chars in merged]


class PlainLayoutExtractor(PDFLayoutExtractor):
    """Fast zero-ML layout extractor backed solely by PyMuPDF rawdict."""

    def extract_pages(self, pdf_path: str) -> list[ExtractedPage]:
        import pymupdf as fitz

        raw_pages: list[tuple[int, float, float, list[list[ExtractedLine]]]] = []
        edge_pairs: list[tuple[str | None, str | None]] = []

        with fitz.open(pdf_path) as doc:
            for page_no, page in enumerate(doc, start=1):
                rot = page.rotation_matrix
                rect = page.rect
                rd = page.get_text("rawdict", sort=True)

                page_blocks: list[list[ExtractedLine]] = []
                flat_texts: list[str] = []
                for block in rd.get("blocks", []):
                    if block.get("type", 0) != 0:
                        continue
                    block_raw_lines: list[list[tuple[str, tuple[float, float, float, float]]]] = []
                    for line in block.get("lines", []):
                        line_chars: list[tuple[str, tuple[float, float, float, float]]] = []
                        for span in line.get("spans", []):
                            for ch_info in span.get("chars", []):
                                ch = ch_info.get("c", "")
                                if not ch:
                                    continue
                                r = fitz.Rect(ch_info["bbox"]) * rot
                                line_chars.append((ch, (float(r.x0), float(r.y0), float(r.x1), float(r.y1))))
                        if any(ch.strip() for ch, _ in line_chars):
                            block_raw_lines.append(line_chars)
                    merged_lines = _merge_same_y_lines(block_raw_lines)
                    if merged_lines:
                        page_blocks.append(merged_lines)
                        for ml in merged_lines:
                            t = ml.text.strip()
                            if t:
                                flat_texts.append(t)

                first = flat_texts[0] if flat_texts else None
                last = flat_texts[-1] if len(flat_texts) > 1 else None
                edge_pairs.append((first, last))
                raw_pages.append((page_no, float(rect.width), float(rect.height), page_blocks))

        repeated = find_repeated_edge_lines(edge_pairs) if self.strip_headers_footers else set()

        extracted_pages: list[ExtractedPage] = []
        for page_no, width, height, page_blocks in raw_pages:
            all_lines = [line for blk in page_blocks for line in blk]
            drop_ids: set[int] = set()
            if repeated and all_lines:
                if normalize_edge_line(all_lines[0].text) in repeated:
                    drop_ids.add(id(all_lines[0]))
                if len(all_lines) > 1 and normalize_edge_line(all_lines[-1].text) in repeated:
                    drop_ids.add(id(all_lines[-1]))

            blocks = []
            for blk_lines in page_blocks:
                kept = [ln for ln in blk_lines if id(ln) not in drop_ids]
                if kept:
                    blocks.append(ExtractedBlock(block_type="paragraph", heading_level=0, lines=kept))
            extracted_pages.append(ExtractedPage(page_no=page_no, width=width, height=height, blocks=blocks))

        return extracted_pages
